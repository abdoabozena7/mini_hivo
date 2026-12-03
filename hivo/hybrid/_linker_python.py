"""Python Layer 1 certificates and structural checks using AST and symtable."""

from __future__ import annotations

import ast
import builtins
from collections.abc import Iterator
import symtable
from types import MappingProxyType
import warnings

from ._linker_common import _dedupe, _IMPURE_FUNC_NAME_PREFIXES
from .swarm_types import ArtifactCertificate

_PYTHON_IMPLICIT_NAMES = frozenset(dir(builtins)) | {
    "__name__",
    "__file__",
    "__doc__",
    "__package__",
    "__spec__",
    "__annotations__",
    "__builtins__",
    "__loader__",
    "__cached__",
    "__debug__",
    "__class__",
    "__module__",
    "__qualname__",
}

_PY_MUTATING_METHODS = frozenset({
    "append",
    "extend",
    "pop",
    "clear",
    "update",
    "sort",
    "insert",
    "remove",
    "reverse",
    "popitem",
})

_PY_IMPURE_MODULE_ROOTS = frozenset({
    "fs",
    "document",
    "console",
    "process",
    "localStorage",
    "sessionStorage",
})

_PY_IMPURE_CALL_NAMES = frozenset({
    "open",
    "print",
    "Path",
    "fetch",
    "writeFileSync",
    "renameSync",
    "unlinkSync",
})

_PY_IMPURE_METHOD_NAMES = frozenset({
    "write",
    "writelines",
    "unlink",
    "replace",
    "open",
    "print",
    "Path",
    "fetch",
    "writeFileSync",
    "renameSync",
    "unlinkSync",
})

_PY_PURE_COMPARISON_BUILTINS = frozenset({
    "sum",
    "len",
    "min",
    "max",
    "set",
    "list",
    "tuple",
    "dict",
    "abs",
    "round",
    "sorted",
    "int",
    "str",
    "float",
    "bool",
    "any",
    "all",
})

_PY_TAUTOLOGY_COMPARE_OPS = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.Gt,
    ast.LtE,
    ast.GtE,
    ast.Is,
    ast.IsNot,
)


def _format_py_arguments(args: ast.arguments, *, drop_self: bool = False) -> str:
    posonly = list(args.posonlyargs)
    regular = list(args.args)
    pos_all = posonly + regular
    num_defaults = len(args.defaults)
    default_start = len(pos_all) - num_defaults

    parts: list[str] = []
    for idx, arg in enumerate(pos_all):
        if drop_self and idx == 0 and arg.arg in {"self", "cls"}:
            continue
        if idx >= default_start:
            parts.append(f"{arg.arg}=...")
        else:
            parts.append(arg.arg)

    if args.vararg is not None:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")

    for kw_arg, kw_default in zip(args.kwonlyargs, args.kw_defaults):
        if kw_default is not None:
            parts.append(f"{kw_arg.arg}=...")
        else:
            parts.append(kw_arg.arg)

    if args.kwarg is not None:
        parts.append(f"**{args.kwarg.arg}")

    return f"({', '.join(parts)})"


def _iter_own_function_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    """Yield AST nodes in a function body without descending into nested functions/classes."""
    stack: list[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        children = list(ast.iter_child_nodes(node))
        stack.extend(reversed(children))


def _root_param_name(expr: ast.AST, param_names: set[str]) -> str | None:
    curr = expr
    while isinstance(curr, (ast.Attribute, ast.Subscript)):
        curr = curr.value
    if isinstance(curr, ast.Name) and curr.id in param_names:
        return curr.id
    return None


def _target_mutates_param(target: ast.AST, param_names: set[str]) -> bool:
    if isinstance(target, (ast.Subscript, ast.Attribute)):
        return _root_param_name(target.value, param_names) is not None
    if isinstance(target, (ast.Tuple, ast.List)):
        return any(_target_mutates_param(elt, param_names) for elt in target.elts)
    if isinstance(target, ast.Starred):
        return _target_mutates_param(target.value, param_names)
    return False


def _is_pure_py_function(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    if fn.name.startswith(_IMPURE_FUNC_NAME_PREFIXES):
        return False

    param_names: set[str] = set()
    for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
        param_names.add(arg.arg)
    if fn.args.vararg is not None:
        param_names.add(fn.args.vararg.arg)
    if fn.args.kwarg is not None:
        param_names.add(fn.args.kwarg.arg)

    has_non_none_return = False
    for node in _iter_own_function_nodes(fn.body):
        if isinstance(node, ast.Return):
            if node.value is not None and not (
                isinstance(node.value, ast.Constant) and node.value.value is None
            ):
                has_non_none_return = True

    if not has_non_none_return:
        return False

    # Inspect entire function subtree (including helper closures) for parameter mutations and I/O effects.
    for node in ast.walk(fn):
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            return False
        if isinstance(node, ast.Name) and node.id in {"localStorage", "sessionStorage"}:
            return False
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in _PY_IMPURE_MODULE_ROOTS:
                return False
            if node.attr.startswith("write_") or node.attr in {"writeFileSync", "renameSync", "unlinkSync"}:
                return False
        if isinstance(node, ast.Assign):
            if any(_target_mutates_param(t, param_names) for t in node.targets):
                return False
        elif isinstance(node, ast.AugAssign):
            if _target_mutates_param(node.target, param_names):
                return False
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if _target_mutates_param(node.target, param_names):
                return False
        elif isinstance(node, ast.Delete):
            if any(_target_mutates_param(t, param_names) for t in node.targets):
                return False
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _PY_IMPURE_CALL_NAMES:
                return False
            if isinstance(node.func, ast.Attribute):
                if node.func.attr.startswith("write_") or node.func.attr in _PY_IMPURE_METHOD_NAMES:
                    return False
                if node.func.attr in _PY_MUTATING_METHODS:
                    if _root_param_name(node.func.value, param_names) is not None:
                        return False

    return True


def _extract_dunder_all(tree: ast.Module) -> tuple[bool, list[str]]:
    has_dunder_all = False
    names: list[str] = []
    for stmt in tree.body:
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets):
                has_dunder_all = True
                value = stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == "__all__":
                has_dunder_all = True
                value = stmt.value
        if isinstance(value, (ast.List, ast.Tuple)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.append(elt.value)
    return has_dunder_all, names


def _extract_python_certificate(rel_path: str, text: str) -> ArtifactCertificate:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text, filename=rel_path)
    except (SyntaxError, ValueError, RecursionError):
        return ArtifactCertificate(path=rel_path, language="python")

    has_dunder_all, dunder_all = _extract_dunder_all(tree)
    dunder_all_set = set(dunder_all)

    exports_list: list[str] = []
    signatures: dict[str, str] = {}
    pure_list: list[str] = []

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_public = not stmt.name.startswith("_") or stmt.name in dunder_all_set
            if is_public:
                exports_list.append(stmt.name)
                signatures[stmt.name] = _format_py_arguments(stmt.args)
                if _is_pure_py_function(stmt):
                    pure_list.append(stmt.name)
        elif isinstance(stmt, ast.ClassDef):
            is_public = not stmt.name.startswith("_") or stmt.name in dunder_all_set
            if is_public:
                exports_list.append(stmt.name)
                for item in stmt.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                        signatures[stmt.name] = _format_py_arguments(item.args, drop_self=True)
                        break
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and (not tgt.id.startswith("_") or tgt.id in dunder_all_set):
                    exports_list.append(tgt.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if not stmt.target.id.startswith("_") or stmt.target.id in dunder_all_set:
                exports_list.append(stmt.target.id)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.module == "__future__":
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound_name = alias.asname or alias.name
                if not bound_name.startswith("_"):
                    if not has_dunder_all or bound_name in dunder_all_set:
                        exports_list.append(bound_name)

    exports_list.extend(dunder_all)

    return ArtifactCertificate(
        path=rel_path,
        language="python",
        exports=_dedupe(exports_list),
        signatures=MappingProxyType(signatures),
        pure_functions=_dedupe(pure_list),
    )


def _iter_symtables(table: symtable.SymbolTable) -> Iterator[symtable.SymbolTable]:
    yield table
    for child in table.get_children():
        yield from _iter_symtables(child)


def _collect_target_names(target: ast.AST) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for elt in target.elts:
            names.update(_collect_target_names(elt))
        return names
    if isinstance(target, ast.Starred):
        return _collect_target_names(target.value)
    return set()


def _collect_match_pattern_names(pattern: ast.AST) -> set[str]:
    if isinstance(pattern, ast.MatchAs):
        names = {pattern.name} if pattern.name is not None else set()
        if pattern.pattern is not None:
            names.update(_collect_match_pattern_names(pattern.pattern))
        return names
    if isinstance(pattern, ast.MatchStar):
        return {pattern.name} if pattern.name is not None else set()
    if isinstance(pattern, ast.MatchMapping):
        names = {pattern.rest} if pattern.rest is not None else set()
        for sub in pattern.patterns:
            names.update(_collect_match_pattern_names(sub))
        return names
    if isinstance(pattern, ast.MatchSequence):
        names = set()
        for sub in pattern.patterns:
            names.update(_collect_match_pattern_names(sub))
        return names
    if isinstance(pattern, ast.MatchClass):
        names = set()
        for sub in (*pattern.patterns, *pattern.kwd_patterns):
            names.update(_collect_match_pattern_names(sub))
        return names
    if isinstance(pattern, ast.MatchOr):
        names = set()
        for sub in pattern.patterns:
            names.update(_collect_match_pattern_names(sub))
        return names
    return set()


_PY_COMP_NODES = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
_PY_TYPE_ALIAS_CLS = getattr(ast, "TypeAlias", ())
_PY_TRY_STAR_CLS = getattr(ast, "TryStar", ())


def _collect_named_expr_targets_in_expr(expr: ast.AST) -> set[str]:
    """Collect PEP 572 `:=` targets that bind in the enclosing non-comprehension scope."""
    targets: set[str] = set()
    stack: list[ast.AST] = [expr]
    while stack:
        curr = stack.pop()
        if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(curr, ast.NamedExpr) and isinstance(curr.target, ast.Name):
            targets.add(curr.target.id)
        stack.extend(ast.iter_child_nodes(curr))
    return targets


def _collect_scope_local_bindings(
    stmts: list[ast.stmt],
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return `(assigned_locals, annotated_only_locals, declared_globals, declared_nonlocals)`."""
    assigned: set[str] = set()
    annotated_only: set[str] = set()
    declared_globals: set[str] = set()
    declared_nonlocals: set[str] = set()

    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assigned.add(node.name)
            for dec in node.decorator_list:
                assigned.update(_collect_named_expr_targets_in_expr(dec))
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                assigned.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, ast.ClassDef):
            assigned.add(node.name)
            for dec in node.decorator_list:
                assigned.update(_collect_named_expr_targets_in_expr(dec))
            for base in node.bases:
                assigned.update(_collect_named_expr_targets_in_expr(base))
            for kw in node.keywords:
                assigned.update(_collect_named_expr_targets_in_expr(kw.value))
            continue
        if isinstance(node, ast.Lambda):
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                assigned.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, _PY_COMP_NODES):
            # Comprehension generator targets do NOT leak; only PEP 572 `:=` binds in enclosing scope.
            assigned.update(_collect_named_expr_targets_in_expr(node))
            continue

        if isinstance(node, ast.Global):
            declared_globals.update(node.names)
            continue
        if isinstance(node, ast.Nonlocal):
            declared_nonlocals.update(node.names)
            continue
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                assigned.update(_collect_target_names(tgt))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                assigned.update(_collect_target_names(node.target))
            elif isinstance(node.target, ast.Name):
                annotated_only.add(node.target.id)
        elif isinstance(node, ast.AugAssign):
            assigned.update(_collect_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            assigned.update(_collect_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    assigned.update(_collect_target_names(item.optional_vars))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    bound_name = alias.asname or alias.name.split(".", 1)[0]
                    assigned.add(bound_name)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                assigned.add(node.name)
        elif isinstance(node, ast.match_case):
            assigned.update(_collect_match_pattern_names(node.pattern))
        elif _PY_TYPE_ALIAS_CLS and isinstance(node, _PY_TYPE_ALIAS_CLS):
            if isinstance(node.name, ast.Name):
                assigned.add(node.name.id)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            assigned.add(node.target.id)

        stack.extend(reversed(list(ast.iter_child_nodes(node))))

    non_local_decls = declared_globals | declared_nonlocals
    assigned -= non_local_decls
    annotated_only = (annotated_only - non_local_decls) - assigned
    return assigned, annotated_only, declared_globals, declared_nonlocals


def _check_python_unbound_symbols(rel_path: str, text: str, tree: ast.Module) -> list[str]:
    has_star_import = any(
        isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
        for node in ast.walk(tree)
    )
    has_future_annotations = any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(alias.name == "annotations" for alias in stmt.names)
        for stmt in tree.body
    )

    mod_assigned, _, _, _ = _collect_scope_local_bindings(tree.body)
    module_bound: set[str] = set(_PYTHON_IMPLICIT_NAMES) | mod_assigned

    # Include symbols declared `global` and assigned/imported inside functions.
    try:
        root_table = symtable.symtable(text, rel_path, "exec")
        for tbl in _iter_symtables(root_table):
            for sym in tbl.get_symbols():
                if sym.is_declared_global() and (sym.is_assigned() or sym.is_imported()):
                    module_bound.add(sym.get_name())
    except (SyntaxError, ValueError):
        pass

    recorded: list[tuple[int, int, str]] = []
    seen_keys: set[tuple[int, str, bool]] = set()

    def report_unbound(
        scope_id: int,
        node: ast.AST,
        name: str,
        *,
        in_comprehension: bool,
        scope_future_locals: frozenset[str],
    ) -> None:
        is_future_local = name in scope_future_locals
        if has_star_import and not is_future_local:
            return
        key = (scope_id, name, in_comprehension)
        if key in seen_keys:
            return
        seen_keys.add(key)
        lineno = getattr(node, "lineno", 0)
        col = getattr(node, "col_offset", 0)
        loc = f" at line {lineno}" if lineno else ""
        if in_comprehension:
            if is_future_local:
                msg = (
                    f"Undefined symbol '{name}' inside comprehension{loc}: '{name}' is unbound "
                    "when this comprehension executes (only bound later in the enclosing scope)."
                )
            else:
                msg = (
                    f"Undefined symbol '{name}' inside comprehension{loc} is referenced without "
                    "being defined or imported."
                )
        elif is_future_local:
            msg = f"Unbound local symbol '{name}'{loc} is referenced before assignment."
        else:
            msg = f"Undefined symbol '{name}'{loc} is referenced without being defined or imported."
        recorded.append((lineno, col, msg))

    def check_scope_stmts(
        stmts: list[ast.stmt],
        *,
        scope_id: int,
        bound: set[str],
        enclosing_func_closure: frozenset[str],
        scope_future_locals: frozenset[str],
        is_class_scope: bool,
        nonclass_bound: frozenset[str],
        loop_backedge_locals: frozenset[str],
        guarded_extra: frozenset[str],
    ) -> None:
        def visit_store_loads(
            target: ast.AST,
            curr_bound: set[str],
            noncomp_bound: set[str],
            active_comps: list[set[str]],
            in_comp: bool,
            curr_guarded: frozenset[str],
        ) -> None:
            if isinstance(target, ast.Attribute):
                visit_expr(target.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
            elif isinstance(target, ast.Subscript):
                visit_expr(target.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                visit_expr(target.slice, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for elt in target.elts:
                    visit_store_loads(elt, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
            elif isinstance(target, ast.Starred):
                visit_store_loads(
                    target.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded
                )

        def visit_match_pattern_loads(
            pat: ast.AST,
            curr_bound: set[str],
            curr_guarded: frozenset[str],
        ) -> None:
            if isinstance(pat, ast.MatchValue):
                visit_expr(pat.value, curr_bound, curr_bound, [], False, curr_guarded)
            elif isinstance(pat, ast.MatchClass):
                visit_expr(pat.cls, curr_bound, curr_bound, [], False, curr_guarded)
                for sub in (*pat.patterns, *pat.kwd_patterns):
                    visit_match_pattern_loads(sub, curr_bound, curr_guarded)
            elif isinstance(pat, ast.MatchMapping):
                for k_expr in pat.keys:
                    if k_expr is not None:
                        visit_expr(k_expr, curr_bound, curr_bound, [], False, curr_guarded)
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, curr_bound, curr_guarded)
            elif isinstance(pat, (ast.MatchSequence, ast.MatchOr)):
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, curr_bound, curr_guarded)
            elif isinstance(pat, ast.MatchAs) and pat.pattern is not None:
                visit_match_pattern_loads(pat.pattern, curr_bound, curr_guarded)

        def visit_expr(
            expr: ast.AST | None,
            curr_bound: set[str],
            noncomp_bound: set[str],
            active_comps: list[set[str]],
            in_comp: bool,
            curr_guarded: frozenset[str],
        ) -> None:
            if expr is None:
                return
            if isinstance(expr, ast.Name):
                if isinstance(expr.ctx, ast.Load):
                    if expr.id not in curr_bound and expr.id not in curr_guarded:
                        report_unbound(
                            scope_id,
                            expr,
                            expr.id,
                            in_comprehension=in_comp,
                            scope_future_locals=scope_future_locals,
                        )
                return

            if isinstance(expr, ast.NamedExpr):
                visit_expr(expr.value, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                if isinstance(expr.target, ast.Name):
                    tname = expr.target.id
                    curr_bound.add(tname)
                    noncomp_bound.add(tname)
                    for comp_s in active_comps:
                        comp_s.add(tname)
                return

            if isinstance(expr, _PY_COMP_NODES):
                if expr.generators:
                    # `generators[0].iter` is evaluated in the enclosing scope.
                    visit_expr(
                        expr.generators[0].iter,
                        curr_bound,
                        noncomp_bound,
                        active_comps,
                        in_comp,
                        curr_guarded,
                    )
                base_for_comp = set(nonclass_bound) if (is_class_scope and not in_comp) else set(curr_bound)
                comp_bound = base_for_comp
                next_active = [*active_comps, comp_bound]
                for gen_idx, gen in enumerate(expr.generators):
                    if gen_idx > 0:
                        visit_expr(
                            gen.iter,
                            comp_bound,
                            noncomp_bound,
                            next_active,
                            True,
                            curr_guarded,
                        )
                    visit_store_loads(
                        gen.target,
                        comp_bound,
                        noncomp_bound,
                        next_active,
                        True,
                        curr_guarded,
                    )
                    comp_bound.update(_collect_target_names(gen.target))
                    for if_clause in gen.ifs:
                        visit_expr(
                            if_clause,
                            comp_bound,
                            noncomp_bound,
                            next_active,
                            True,
                            curr_guarded,
                        )
                if isinstance(expr, ast.DictComp):
                    visit_expr(expr.key, comp_bound, noncomp_bound, next_active, True, curr_guarded)
                    visit_expr(expr.value, comp_bound, noncomp_bound, next_active, True, curr_guarded)
                else:
                    visit_expr(expr.elt, comp_bound, noncomp_bound, next_active, True, curr_guarded)
                return

            if isinstance(expr, ast.Lambda):
                for dflt in (*expr.args.defaults, *(d for d in expr.args.kw_defaults if d is not None)):
                    visit_expr(dflt, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                lam_params = {
                    a.arg for a in (*expr.args.posonlyargs, *expr.args.args, *expr.args.kwonlyargs)
                }
                if expr.args.vararg is not None:
                    lam_params.add(expr.args.vararg.arg)
                if expr.args.kwarg is not None:
                    lam_params.add(expr.args.kwarg.arg)
                lam_base = set(nonclass_bound) if (is_class_scope and not in_comp) else set(curr_bound)
                lam_bound = lam_base | set(curr_guarded) | set(enclosing_func_closure) | set(scope_future_locals) | lam_params
                visit_expr(expr.body, lam_bound, lam_bound, [], False, frozenset())
                return

            if isinstance(expr, ast.IfExp):
                visit_expr(expr.test, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                visit_expr(expr.body, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                visit_expr(expr.orelse, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                return

            if isinstance(expr, ast.Dict):
                for k_item, v_item in zip(expr.keys, expr.values):
                    if k_item is not None:
                        visit_expr(k_item, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                    visit_expr(v_item, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)
                return

            for child in ast.iter_child_nodes(expr):
                visit_expr(child, curr_bound, noncomp_bound, active_comps, in_comp, curr_guarded)

        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    visit_expr(dec, bound, bound, [], False, guarded_extra)
                tp_names = {
                    tp.name for tp in getattr(stmt, "type_params", ()) if hasattr(tp, "name")
                }
                sig_bound = bound | tp_names
                for dflt in (*stmt.args.defaults, *(d for d in stmt.args.kw_defaults if d is not None)):
                    visit_expr(dflt, bound, bound, [], False, guarded_extra)
                if not has_future_annotations:
                    for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
                        visit_expr(arg.annotation, sig_bound, bound, [], False, guarded_extra)
                    if stmt.args.vararg is not None:
                        visit_expr(stmt.args.vararg.annotation, sig_bound, bound, [], False, guarded_extra)
                    if stmt.args.kwarg is not None:
                        visit_expr(stmt.args.kwarg.annotation, sig_bound, bound, [], False, guarded_extra)
                    visit_expr(stmt.returns, sig_bound, bound, [], False, guarded_extra)
                bound.add(stmt.name)

                fn_params = {
                    a.arg for a in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs)
                } | tp_names
                if stmt.args.vararg is not None:
                    fn_params.add(stmt.args.vararg.arg)
                if stmt.args.kwarg is not None:
                    fn_params.add(stmt.args.kwarg.arg)

                fn_assigned, fn_ann_only, _, _ = _collect_scope_local_bindings(stmt.body)
                fn_all_locals = fn_assigned | fn_ann_only
                outer_for_fn = enclosing_func_closure
                fn_init_bound = ((module_bound | outer_for_fn | {stmt.name}) - fn_all_locals) | fn_params
                next_closure = frozenset(outer_for_fn | fn_params | fn_assigned | {stmt.name})
                check_scope_stmts(
                    stmt.body,
                    scope_id=id(stmt),
                    bound=fn_init_bound,
                    enclosing_func_closure=next_closure,
                    scope_future_locals=frozenset(fn_all_locals | fn_params),
                    is_class_scope=False,
                    nonclass_bound=frozenset(),
                    loop_backedge_locals=frozenset(),
                    guarded_extra=frozenset(),
                )

            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    visit_expr(dec, bound, bound, [], False, guarded_extra)
                tp_names = {
                    tp.name for tp in getattr(stmt, "type_params", ()) if hasattr(tp, "name")
                }
                cls_hdr_bound = bound | tp_names
                for base in stmt.bases:
                    visit_expr(base, cls_hdr_bound, bound, [], False, guarded_extra)
                for kw in stmt.keywords:
                    visit_expr(kw.value, cls_hdr_bound, bound, [], False, guarded_extra)
                bound.add(stmt.name)

                cls_assigned, cls_ann_only, _, _ = _collect_scope_local_bindings(stmt.body)
                cls_nonclass = (
                    nonclass_bound
                    if is_class_scope
                    else frozenset(bound | guarded_extra)
                )
                cls_body_bound = set(cls_hdr_bound) | {stmt.name}
                next_closure = (
                    enclosing_func_closure | {stmt.name}
                    if enclosing_func_closure
                    else frozenset({stmt.name})
                )
                check_scope_stmts(
                    stmt.body,
                    scope_id=id(stmt),
                    bound=cls_body_bound,
                    enclosing_func_closure=next_closure,
                    scope_future_locals=frozenset(cls_assigned | cls_ann_only),
                    is_class_scope=True,
                    nonclass_bound=cls_nonclass,
                    loop_backedge_locals=frozenset(),
                    guarded_extra=frozenset(),
                )

            elif isinstance(stmt, ast.Assign):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)
                for tgt in stmt.targets:
                    visit_store_loads(tgt, bound, bound, [], False, guarded_extra)
                    bound.update(_collect_target_names(tgt))

            elif isinstance(stmt, ast.AnnAssign):
                if not has_future_annotations:
                    visit_expr(stmt.annotation, bound, bound, [], False, guarded_extra)
                if stmt.value is not None:
                    visit_expr(stmt.value, bound, bound, [], False, guarded_extra)
                    visit_store_loads(stmt.target, bound, bound, [], False, guarded_extra)
                    bound.update(_collect_target_names(stmt.target))

            elif isinstance(stmt, ast.AugAssign):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)
                if isinstance(stmt.target, ast.Name):
                    if stmt.target.id not in bound and stmt.target.id not in guarded_extra:
                        report_unbound(
                            scope_id,
                            stmt.target,
                            stmt.target.id,
                            in_comprehension=False,
                            scope_future_locals=scope_future_locals,
                        )
                    bound.add(stmt.target.id)
                else:
                    visit_store_loads(stmt.target, bound, bound, [], False, guarded_extra)

            elif _PY_TYPE_ALIAS_CLS and isinstance(stmt, _PY_TYPE_ALIAS_CLS):
                tp_names = {
                    tp.name for tp in getattr(stmt, "type_params", ()) if hasattr(tp, "name")
                }
                if isinstance(stmt.name, ast.Name):
                    bound.add(stmt.name.id)
                ta_bound = set(bound) | module_bound | tp_names
                visit_expr(stmt.value, ta_bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Delete):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        if tgt.id not in bound and tgt.id not in guarded_extra:
                            report_unbound(
                                scope_id,
                                tgt,
                                tgt.id,
                                in_comprehension=False,
                                scope_future_locals=scope_future_locals,
                            )
                    else:
                        visit_store_loads(tgt, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                visit_expr(stmt.iter, bound, bound, [], False, guarded_extra)
                visit_store_loads(stmt.target, bound, bound, [], False, guarded_extra)
                target_names = _collect_target_names(stmt.target)
                loop_bound = set(bound) | target_names
                body_assigned, _, _, _ = _collect_scope_local_bindings(stmt.body)
                next_backedge = loop_backedge_locals | frozenset(body_assigned)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=loop_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=next_backedge,
                    guarded_extra=guarded_extra,
                )
                orelse_bound = set(loop_bound)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=orelse_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                bound.update(loop_bound | orelse_bound)

            elif isinstance(stmt, ast.While):
                visit_expr(stmt.test, bound, bound, [], False, guarded_extra)
                loop_bound = set(bound)
                body_assigned, _, _, _ = _collect_scope_local_bindings(stmt.body)
                next_backedge = loop_backedge_locals | frozenset(body_assigned)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=loop_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=next_backedge,
                    guarded_extra=guarded_extra,
                )
                orelse_bound = set(loop_bound)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=orelse_bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                bound.update(loop_bound | orelse_bound)

            elif isinstance(stmt, ast.If):
                visit_expr(stmt.test, bound, bound, [], False, guarded_extra)
                branch_guarded = guarded_extra | loop_backedge_locals
                b_then = set(bound)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=b_then,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=branch_guarded,
                )
                b_else = set(bound)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=b_else,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=branch_guarded,
                )
                bound.update(b_then | b_else)

            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    visit_expr(item.context_expr, bound, bound, [], False, guarded_extra)
                    if item.optional_vars is not None:
                        visit_store_loads(item.optional_vars, bound, bound, [], False, guarded_extra)
                        bound.update(_collect_target_names(item.optional_vars))
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )

            elif isinstance(stmt, ast.Try) or (_PY_TRY_STAR_CLS and isinstance(stmt, _PY_TRY_STAR_CLS)):
                try_assigned, _, _, _ = _collect_scope_local_bindings(stmt.body)
                b_try = set(bound)
                check_scope_stmts(
                    stmt.body,
                    scope_id=scope_id,
                    bound=b_try,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                branch_guarded = guarded_extra | loop_backedge_locals
                after_handlers: set[str] = set()
                for handler in stmt.handlers:
                    hdr_bound = set(bound) | b_try
                    if handler.type is not None:
                        visit_expr(handler.type, hdr_bound, hdr_bound, [], False, branch_guarded)
                    b_h = set(bound) | b_try | try_assigned
                    had_exc_name = handler.name in b_h if handler.name else False
                    if handler.name:
                        b_h.add(handler.name)
                    check_scope_stmts(
                        handler.body,
                        scope_id=scope_id,
                        bound=b_h,
                        enclosing_func_closure=enclosing_func_closure,
                        scope_future_locals=scope_future_locals,
                        is_class_scope=is_class_scope,
                        nonclass_bound=nonclass_bound,
                        loop_backedge_locals=loop_backedge_locals,
                        guarded_extra=branch_guarded,
                    )
                    if handler.name and not had_exc_name:
                        b_h.discard(handler.name)
                    after_handlers.update(b_h)
                b_orelse = set(b_try)
                check_scope_stmts(
                    stmt.orelse,
                    scope_id=scope_id,
                    bound=b_orelse,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )
                bound.update(b_try | after_handlers | b_orelse)
                check_scope_stmts(
                    stmt.finalbody,
                    scope_id=scope_id,
                    bound=bound,
                    enclosing_func_closure=enclosing_func_closure,
                    scope_future_locals=scope_future_locals,
                    is_class_scope=is_class_scope,
                    nonclass_bound=nonclass_bound,
                    loop_backedge_locals=loop_backedge_locals,
                    guarded_extra=guarded_extra,
                )

            elif isinstance(stmt, ast.Match):
                visit_expr(stmt.subject, bound, bound, [], False, guarded_extra)
                branch_guarded = guarded_extra | loop_backedge_locals
                after_cases = set(bound)
                for case in stmt.cases:
                    visit_match_pattern_loads(case.pattern, bound, guarded_extra)
                    b_case = set(bound) | _collect_match_pattern_names(case.pattern)
                    if case.guard is not None:
                        visit_expr(case.guard, b_case, b_case, [], False, branch_guarded)
                    check_scope_stmts(
                        case.body,
                        scope_id=scope_id,
                        bound=b_case,
                        enclosing_func_closure=enclosing_func_closure,
                        scope_future_locals=scope_future_locals,
                        is_class_scope=is_class_scope,
                        nonclass_bound=nonclass_bound,
                        loop_backedge_locals=loop_backedge_locals,
                        guarded_extra=branch_guarded,
                    )
                    after_cases.update(b_case)
                bound.update(after_cases)

            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    if alias.name != "*":
                        bound.add(alias.asname or alias.name.split(".", 1)[0])

            elif isinstance(stmt, ast.Return):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Raise):
                visit_expr(stmt.exc, bound, bound, [], False, guarded_extra)
                visit_expr(stmt.cause, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Assert):
                visit_expr(stmt.test, bound, bound, [], False, guarded_extra)
                visit_expr(stmt.msg, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, ast.Expr):
                visit_expr(stmt.value, bound, bound, [], False, guarded_extra)

            elif isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
                continue

            else:
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.expr):
                        visit_expr(child, bound, bound, [], False, guarded_extra)

    top_init_bound = set(_PYTHON_IMPLICIT_NAMES) | (module_bound - mod_assigned)
    check_scope_stmts(
        tree.body,
        scope_id=id(tree),
        bound=top_init_bound,
        enclosing_func_closure=frozenset(),
        scope_future_locals=frozenset(mod_assigned),
        is_class_scope=False,
        nonclass_bound=frozenset(),
        loop_backedge_locals=frozenset(),
        guarded_extra=frozenset(),
    )

    recorded.sort(key=lambda item: (item[0], item[1]))
    return [msg for _, _, msg in recorded]


_check_python_unbound_names = _check_python_unbound_symbols


def _is_pure_py_comparison_side(expr: ast.AST) -> bool:
    for sub in ast.walk(expr):
        if isinstance(sub, (ast.NamedExpr, ast.Yield, ast.YieldFrom, ast.Await)):
            return False
        if isinstance(sub, ast.Call):
            if not (isinstance(sub.func, ast.Name) and sub.func.id in _PY_PURE_COMPARISON_BUILTINS):
                return False
    return True


def _check_python_tautological_comparisons(tree: ast.Module) -> list[str]:
    hits: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and len(node.comparators) == 1
            and isinstance(node.ops[0], _PY_TAUTOLOGY_COMPARE_OPS)
            and ast.dump(node.left) == ast.dump(node.comparators[0])
            and _is_pure_py_comparison_side(node.left)
        ):
            lineno = getattr(node, "lineno", 0)
            col = getattr(node, "col_offset", 0)
            hits.append(
                (
                    lineno,
                    col,
                    f"Tautological/contradictory comparison at line {lineno}: left and right sides are identical expressions.",
                )
            )
    hits.sort(key=lambda item: (item[0], item[1]))
    return [msg for _, _, msg in hits]


def _for_loop_has_own_break(loop_stmt: ast.For | ast.AsyncFor) -> bool:
    """Return True if `loop_stmt.body` contains a `break` targeting `loop_stmt`."""
    stack: list[ast.AST] = list(reversed(loop_stmt.body))
    while stack:
        curr = stack.pop()
        if isinstance(curr, ast.Break):
            return True
        if isinstance(curr, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(curr, (ast.For, ast.AsyncFor, ast.While)):
            # `break` in an inner loop's `body` exits the inner loop, whereas `break` in `orelse` exits `loop_stmt`.
            stack.extend(reversed(curr.orelse))
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(curr))))
    return False


def _collect_block_non_for_bindings(stmts: list[ast.stmt]) -> set[str]:
    """Collect names bound in `stmts` outside `For`/`AsyncFor` targets, comprehension targets, and `except as`."""
    non_for: set[str] = set()
    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            non_for.add(node.name)
            for dec in node.decorator_list:
                non_for.update(_collect_named_expr_targets_in_expr(dec))
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                non_for.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, ast.ClassDef):
            non_for.add(node.name)
            for dec in node.decorator_list:
                non_for.update(_collect_named_expr_targets_in_expr(dec))
            for base in node.bases:
                non_for.update(_collect_named_expr_targets_in_expr(base))
            for kw in node.keywords:
                non_for.update(_collect_named_expr_targets_in_expr(kw.value))
            continue
        if isinstance(node, ast.Lambda):
            for dflt in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
                non_for.update(_collect_named_expr_targets_in_expr(dflt))
            continue
        if isinstance(node, _PY_COMP_NODES):
            non_for.update(_collect_named_expr_targets_in_expr(node))
            continue
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            non_for.update(node.names)
            continue

        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                non_for.update(_collect_target_names(tgt))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                non_for.update(_collect_target_names(node.target))
        elif isinstance(node, ast.AugAssign):
            non_for.update(_collect_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    non_for.update(_collect_target_names(item.optional_vars))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    non_for.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.match_case):
            non_for.update(_collect_match_pattern_names(node.pattern))
        elif _PY_TYPE_ALIAS_CLS and isinstance(node, _PY_TYPE_ALIAS_CLS):
            if isinstance(node.name, ast.Name):
                non_for.add(node.name.id)
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            non_for.add(node.target.id)

        stack.extend(reversed(list(ast.iter_child_nodes(node))))

    return non_for


def _collect_function_declared_nonlocals_and_globals(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> set[str]:
    names: set[str] = set()
    stack: list[ast.AST] = list(reversed(fn.body))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return names


def _check_python_stale_for_vars_in_comprehensions(tree: ast.Module) -> list[str]:
    hits: list[tuple[int, int, str]] = []

    def check_function(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        init_non_for: set[str] = {fn.name, "_"} | _collect_function_declared_nonlocals_and_globals(fn)
        for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
            init_non_for.add(arg.arg)
        if fn.args.vararg is not None:
            init_non_for.add(fn.args.vararg.arg)
        if fn.args.kwarg is not None:
            init_non_for.add(fn.args.kwarg.arg)
        for tp in getattr(fn, "type_params", ()):
            if hasattr(tp, "name"):
                init_non_for.add(tp.name)

        seen_in_fn: set[tuple[int, str]] = set()

        def visit_store_loads(
            target: ast.AST,
            stale: set[str],
            non_for: set[str],
            active_for: frozenset[str],
            comp_bound: set[str],
            enclosing_comp: ast.AST | None,
            in_comp: bool,
        ) -> None:
            if isinstance(target, ast.Attribute):
                visit_expr(target.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
            elif isinstance(target, ast.Subscript):
                visit_expr(target.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
                visit_expr(target.slice, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for elt in target.elts:
                    visit_store_loads(
                        elt, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp
                    )
            elif isinstance(target, ast.Starred):
                visit_store_loads(
                    target.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp
                )

        def visit_match_pattern_loads(
            pat: ast.AST,
            stale: set[str],
            non_for: set[str],
            active_for: frozenset[str],
        ) -> None:
            if isinstance(pat, ast.MatchValue):
                visit_expr(pat.value, stale, non_for, active_for, set(), None, False)
            elif isinstance(pat, ast.MatchClass):
                visit_expr(pat.cls, stale, non_for, active_for, set(), None, False)
                for sub in (*pat.patterns, *pat.kwd_patterns):
                    visit_match_pattern_loads(sub, stale, non_for, active_for)
            elif isinstance(pat, ast.MatchMapping):
                for k_expr in pat.keys:
                    if k_expr is not None:
                        visit_expr(k_expr, stale, non_for, active_for, set(), None, False)
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, stale, non_for, active_for)
            elif isinstance(pat, (ast.MatchSequence, ast.MatchOr)):
                for sub in pat.patterns:
                    visit_match_pattern_loads(sub, stale, non_for, active_for)
            elif isinstance(pat, ast.MatchAs) and pat.pattern is not None:
                visit_match_pattern_loads(pat.pattern, stale, non_for, active_for)

        def visit_expr(
            expr: ast.AST | None,
            stale: set[str],
            non_for: set[str],
            active_for: frozenset[str],
            comp_bound: set[str],
            enclosing_comp: ast.AST | None,
            in_comp: bool,
        ) -> None:
            if expr is None:
                return
            if isinstance(expr, ast.Name):
                if isinstance(expr.ctx, ast.Load) and in_comp and enclosing_comp is not None:
                    name = expr.id
                    if (
                        name in stale
                        and name not in comp_bound
                        and name not in active_for
                        and name not in non_for
                    ):
                        key = (id(enclosing_comp), name)
                        if key not in seen_in_fn:
                            seen_in_fn.add(key)
                            lineno = getattr(expr, "lineno", 0) or getattr(enclosing_comp, "lineno", 0)
                            col = getattr(expr, "col_offset", 0)
                            hits.append(
                                (
                                    lineno,
                                    col,
                                    f"Stale loop variable '{name}' read inside comprehension at line {lineno}: "
                                    f"'{name}' retains only the final value from an earlier 'for' loop "
                                    f"(bind '{name}' in the comprehension target instead of '_').",
                                )
                            )
                return

            if isinstance(expr, ast.NamedExpr):
                visit_expr(expr.value, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
                if isinstance(expr.target, ast.Name):
                    non_for.add(expr.target.id)
                    stale.discard(expr.target.id)
                    comp_bound.add(expr.target.id)
                return

            if isinstance(expr, _PY_COMP_NODES):
                inner_comp_bound = set(comp_bound)
                for gen in expr.generators:
                    visit_expr(gen.iter, stale, non_for, active_for, inner_comp_bound, expr, True)
                    visit_store_loads(
                        gen.target, stale, non_for, active_for, inner_comp_bound, expr, True
                    )
                    inner_comp_bound.update(_collect_target_names(gen.target))
                    for if_clause in gen.ifs:
                        visit_expr(
                            if_clause, stale, non_for, active_for, inner_comp_bound, expr, True
                        )
                if isinstance(expr, ast.DictComp):
                    visit_expr(expr.key, stale, non_for, active_for, inner_comp_bound, expr, True)
                    visit_expr(expr.value, stale, non_for, active_for, inner_comp_bound, expr, True)
                else:
                    visit_expr(expr.elt, stale, non_for, active_for, inner_comp_bound, expr, True)
                return

            if isinstance(expr, ast.Lambda):
                for dflt in (*expr.args.defaults, *(d for d in expr.args.kw_defaults if d is not None)):
                    visit_expr(dflt, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)
                lam_params = {
                    a.arg for a in (*expr.args.posonlyargs, *expr.args.args, *expr.args.kwonlyargs)
                }
                if expr.args.vararg is not None:
                    lam_params.add(expr.args.vararg.arg)
                if expr.args.kwarg is not None:
                    lam_params.add(expr.args.kwarg.arg)
                visit_expr(
                    expr.body,
                    stale,
                    non_for,
                    active_for,
                    comp_bound | lam_params,
                    enclosing_comp,
                    in_comp,
                )
                return

            for child in ast.iter_child_nodes(expr):
                visit_expr(child, stale, non_for, active_for, comp_bound, enclosing_comp, in_comp)

        def walk_stmts(
            stmts: list[ast.stmt],
            stale_in: set[str],
            non_for_in: set[str],
            active_for: frozenset[str],
        ) -> tuple[set[str], set[str], bool]:
            curr_stale = set(stale_in)
            curr_non_for = set(non_for_in)
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in stmt.decorator_list:
                        visit_expr(dec, curr_stale, curr_non_for, active_for, set(), None, False)
                    for dflt in (*stmt.args.defaults, *(d for d in stmt.args.kw_defaults if d is not None)):
                        visit_expr(dflt, curr_stale, curr_non_for, active_for, set(), None, False)
                    curr_non_for.add(stmt.name)
                    curr_stale.discard(stmt.name)
                elif isinstance(stmt, ast.ClassDef):
                    for dec in stmt.decorator_list:
                        visit_expr(dec, curr_stale, curr_non_for, active_for, set(), None, False)
                    for base in stmt.bases:
                        visit_expr(base, curr_stale, curr_non_for, active_for, set(), None, False)
                    for kw in stmt.keywords:
                        visit_expr(kw.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    curr_non_for.add(stmt.name)
                    curr_stale.discard(stmt.name)
                elif isinstance(stmt, ast.Assign):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    for tgt in stmt.targets:
                        visit_store_loads(
                            tgt, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                        bound_names = _collect_target_names(tgt)
                        curr_non_for.update(bound_names)
                        curr_stale -= bound_names
                elif isinstance(stmt, ast.AnnAssign):
                    if stmt.value is not None:
                        visit_expr(
                            stmt.value, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                        visit_store_loads(
                            stmt.target, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                        bound_names = _collect_target_names(stmt.target)
                        curr_non_for.update(bound_names)
                        curr_stale -= bound_names
                elif isinstance(stmt, ast.AugAssign):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_store_loads(
                        stmt.target, curr_stale, curr_non_for, active_for, set(), None, False
                    )
                    bound_names = _collect_target_names(stmt.target)
                    curr_non_for.update(bound_names)
                    curr_stale -= bound_names
                elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                    visit_expr(stmt.iter, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_store_loads(
                        stmt.target, curr_stale, curr_non_for, active_for, set(), None, False
                    )
                    target_names = _collect_target_names(stmt.target) - {"_"}
                    body_backedge_non_for = _collect_block_non_for_bindings(stmt.body)
                    body_active = active_for | frozenset(target_names)
                    body_in_non_for = curr_non_for | body_backedge_non_for
                    body_in_stale = (curr_stale - target_names) - body_in_non_for
                    body_out_stale, body_out_non_for, _ = walk_stmts(
                        stmt.body, body_in_stale, body_in_non_for, body_active
                    )
                    post_iter_non_for = curr_non_for | body_out_non_for
                    post_iter_stale = ((curr_stale | body_out_stale) - post_iter_non_for) - active_for
                    has_break = _for_loop_has_own_break(stmt)
                    new_for_only = (target_names - post_iter_non_for) - active_for
                    orelse_in_stale = (post_iter_stale | new_for_only) - active_for
                    orelse_out_stale, orelse_out_non_for, _ = walk_stmts(
                        stmt.orelse, orelse_in_stale, post_iter_non_for, active_for
                    )
                    if has_break:
                        curr_non_for = post_iter_non_for | orelse_out_non_for | target_names
                        curr_stale = (
                            (post_iter_stale | orelse_out_stale) - curr_non_for - target_names
                        ) - active_for
                    else:
                        curr_non_for = post_iter_non_for | orelse_out_non_for
                        curr_stale = (
                            (post_iter_stale | orelse_out_stale | new_for_only) - curr_non_for
                        ) - active_for
                elif isinstance(stmt, ast.While):
                    body_backedge_non_for = _collect_block_non_for_bindings(stmt.body)
                    loop_non_for = curr_non_for | body_backedge_non_for
                    loop_stale = curr_stale - loop_non_for
                    visit_expr(stmt.test, loop_stale, loop_non_for, active_for, set(), None, False)
                    body_out_stale, body_out_non_for, _ = walk_stmts(
                        stmt.body, loop_stale, loop_non_for, active_for
                    )
                    post_body_non_for = loop_non_for | body_out_non_for
                    post_body_stale = ((curr_stale | body_out_stale) - post_body_non_for) - active_for
                    orelse_out_stale, orelse_out_non_for, _ = walk_stmts(
                        stmt.orelse, post_body_stale, post_body_non_for, active_for
                    )
                    curr_non_for = post_body_non_for | orelse_out_non_for
                    curr_stale = ((post_body_stale | orelse_out_stale) - curr_non_for) - active_for
                elif isinstance(stmt, ast.If):
                    visit_expr(stmt.test, curr_stale, curr_non_for, active_for, set(), None, False)
                    then_stale, then_non_for, then_term = walk_stmts(
                        stmt.body, curr_stale, curr_non_for, active_for
                    )
                    else_stale, else_non_for, else_term = walk_stmts(
                        stmt.orelse, curr_stale, curr_non_for, active_for
                    )
                    if then_term and else_term:
                        return set(), curr_non_for, True
                    if then_term:
                        curr_non_for = else_non_for
                        curr_stale = else_stale - curr_non_for
                    elif else_term:
                        curr_non_for = then_non_for
                        curr_stale = then_stale - curr_non_for
                    else:
                        curr_non_for = then_non_for | else_non_for
                        curr_stale = (then_stale | else_stale) - curr_non_for
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    for item in stmt.items:
                        visit_expr(
                            item.context_expr,
                            curr_stale,
                            curr_non_for,
                            active_for,
                            set(),
                            None,
                            False,
                        )
                        if item.optional_vars is not None:
                            visit_store_loads(
                                item.optional_vars,
                                curr_stale,
                                curr_non_for,
                                active_for,
                                set(),
                                None,
                                False,
                            )
                            bound_names = _collect_target_names(item.optional_vars)
                            curr_non_for.update(bound_names)
                            curr_stale -= bound_names
                    curr_stale, curr_non_for, body_term = walk_stmts(
                        stmt.body, curr_stale, curr_non_for, active_for
                    )
                    if body_term:
                        return curr_stale, curr_non_for, True
                elif isinstance(stmt, ast.Try) or (
                    _PY_TRY_STAR_CLS and isinstance(stmt, _PY_TRY_STAR_CLS)
                ):
                    try_stale, try_non_for, try_term = walk_stmts(
                        stmt.body, curr_stale, curr_non_for, active_for
                    )
                    live_stale: list[set[str]] = []
                    live_non_for: list[set[str]] = []
                    if not try_term:
                        orelse_stale, orelse_non_for, orelse_term = walk_stmts(
                            stmt.orelse, try_stale, try_non_for, active_for
                        )
                        if not orelse_term:
                            live_stale.append(orelse_stale)
                            live_non_for.append(orelse_non_for)
                    for handler in stmt.handlers:
                        hdr_non_for = curr_non_for | try_non_for
                        hdr_stale = (curr_stale | try_stale) - hdr_non_for
                        if handler.type is not None:
                            visit_expr(
                                handler.type, hdr_stale, hdr_non_for, active_for, set(), None, False
                            )
                        had_exc_non_for = handler.name in hdr_non_for if handler.name else False
                        h_in_non_for = set(hdr_non_for)
                        h_in_stale = set(hdr_stale)
                        if handler.name:
                            h_in_non_for.add(handler.name)
                            h_in_stale.discard(handler.name)
                        h_stale, h_non_for, h_term = walk_stmts(
                            handler.body, h_in_stale, h_in_non_for, active_for
                        )
                        if handler.name and not had_exc_non_for:
                            if handler.name not in _collect_block_non_for_bindings(handler.body):
                                h_non_for.discard(handler.name)
                        if not h_term:
                            live_stale.append(h_stale)
                            live_non_for.append(h_non_for)
                    fin_in_non_for = (
                        set().union(*live_non_for) if live_non_for else (curr_non_for | try_non_for)
                    )
                    fin_in_stale = (
                        set().union(*live_stale) if live_stale else (curr_stale | try_stale)
                    ) - fin_in_non_for
                    fin_stale, fin_non_for, fin_term = walk_stmts(
                        stmt.finalbody, fin_in_stale, fin_in_non_for, active_for
                    )
                    if fin_term or not live_stale:
                        return fin_stale, fin_non_for, True
                    curr_non_for = fin_non_for
                    curr_stale = fin_stale - curr_non_for
                elif isinstance(stmt, ast.Match):
                    visit_expr(
                        stmt.subject, curr_stale, curr_non_for, active_for, set(), None, False
                    )
                    live_stale = []
                    live_non_for = []
                    has_irrefutable = False
                    for case in stmt.cases:
                        visit_match_pattern_loads(case.pattern, curr_stale, curr_non_for, active_for)
                        pat_names = _collect_match_pattern_names(case.pattern)
                        c_in_non_for = curr_non_for | pat_names
                        c_in_stale = curr_stale - c_in_non_for
                        if case.guard is not None:
                            visit_expr(
                                case.guard, c_in_stale, c_in_non_for, active_for, set(), None, False
                            )
                        elif isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
                            has_irrefutable = True
                        c_stale, c_non_for, c_term = walk_stmts(
                            case.body, c_in_stale, c_in_non_for, active_for
                        )
                        if not c_term:
                            live_stale.append(c_stale)
                            live_non_for.append(c_non_for)
                    if not has_irrefutable:
                        live_stale.append(set(curr_stale))
                        live_non_for.append(set(curr_non_for))
                    if not live_stale:
                        return set(), curr_non_for, True
                    curr_non_for = set().union(*live_non_for)
                    curr_stale = set().union(*live_stale) - curr_non_for
                elif isinstance(stmt, ast.Return):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                    return curr_stale, curr_non_for, True
                elif isinstance(stmt, ast.Raise):
                    visit_expr(stmt.exc, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_expr(stmt.cause, curr_stale, curr_non_for, active_for, set(), None, False)
                    return curr_stale, curr_non_for, True
                elif isinstance(stmt, (ast.Break, ast.Continue)):
                    return curr_stale, curr_non_for, True
                elif isinstance(stmt, ast.Assert):
                    visit_expr(stmt.test, curr_stale, curr_non_for, active_for, set(), None, False)
                    visit_expr(stmt.msg, curr_stale, curr_non_for, active_for, set(), None, False)
                elif isinstance(stmt, ast.Delete):
                    for tgt in stmt.targets:
                        visit_store_loads(
                            tgt, curr_stale, curr_non_for, active_for, set(), None, False
                        )
                elif isinstance(stmt, ast.Expr):
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                elif _PY_TYPE_ALIAS_CLS and isinstance(stmt, _PY_TYPE_ALIAS_CLS):
                    if isinstance(stmt.name, ast.Name):
                        curr_non_for.add(stmt.name.id)
                        curr_stale.discard(stmt.name.id)
                    visit_expr(stmt.value, curr_stale, curr_non_for, active_for, set(), None, False)
                elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    for alias in stmt.names:
                        if alias.name != "*":
                            bound_name = alias.asname or alias.name.split(".", 1)[0]
                            curr_non_for.add(bound_name)
                            curr_stale.discard(bound_name)
                elif isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass)):
                    continue
                else:
                    for child in ast.iter_child_nodes(stmt):
                        if isinstance(child, ast.expr):
                            visit_expr(
                                child, curr_stale, curr_non_for, active_for, set(), None, False
                            )
            return curr_stale, curr_non_for, False

        walk_stmts(fn.body, set(), init_non_for, frozenset())

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_function(node)

    hits.sort(key=lambda item: (item[0], item[1]))
    return [msg for _, _, msg in hits]


def _is_py_module_exports_target(target: ast.AST) -> bool:
    if not isinstance(target, ast.Attribute):
        return False
    if isinstance(target.value, ast.Name) and target.value.id == "module" and target.attr == "exports":
        return True
    if (
        isinstance(target.value, ast.Attribute)
        and isinstance(target.value.value, ast.Name)
        and target.value.value.id == "module"
        and target.value.attr == "exports"
    ):
        return True
    return False


def _is_py_identifier_keyed_exports_dict(targets: list[ast.AST], value: ast.AST | None) -> bool:
    if not any(isinstance(t, ast.Name) and t.id == "exports" for t in targets):
        return False
    if not isinstance(value, ast.Dict):
        return False
    dict_keys = [k for k in value.keys if k is not None]
    return bool(dict_keys) and all(isinstance(k, ast.Name) for k in dict_keys)


def _check_python_js_exports(tree: ast.Module, target_file_display: str) -> list[str]:
    issues: list[str] = []
    for stmt in tree.body:
        targets: list[ast.AST] = []
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
            value = stmt.value
        else:
            continue

        if any(_is_py_module_exports_target(t) for t in targets) or _is_py_identifier_keyed_exports_dict(
            targets, value
        ):
            lineno = getattr(stmt, "lineno", 0)
            issues.append(
                f"JavaScript-style 'exports' assignment at line {lineno} in Python module "
                f"'{target_file_display}'; Python modules export top-level functions/classes "
                "directly without 'exports = {...}'."
            )
    return issues


def _is_sys_argv_expr(node: ast.AST, argv_aliases: set[str]) -> bool:
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "sys" and node.attr == "argv":
        return True
    if isinstance(node, ast.Name) and node.id in argv_aliases:
        return True
    return False


def _check_python_sys_argv_bounds(tree: ast.Module, target_file_display: str) -> list[str]:
    """Detect CLI off-by-one `len(sys.argv) != N` checks where N exceeds `max_read_index + 1`."""
    argv_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "sys":
            for alias in node.names:
                if alias.name == "argv":
                    argv_aliases.add(alias.asname or "argv")

    parent_map: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parent_map[id(child)] = parent

    subscript_indices: list[int] = []
    len_checks: list[tuple[int, int]] = []

    for node in ast.walk(tree):
        if not _is_sys_argv_expr(node, argv_aliases):
            continue
        parent = parent_map.get(id(node))
        if isinstance(parent, ast.Subscript) and parent.value is node:
            slc = parent.slice
            if isinstance(slc, ast.Constant) and isinstance(slc.value, int) and not isinstance(slc.value, bool) and slc.value >= 0:
                subscript_indices.append(slc.value)
            else:
                return []
        elif (
            isinstance(parent, ast.Call)
            and len(parent.args) == 1
            and parent.args[0] is node
            and isinstance(parent.func, ast.Name)
            and parent.func.id == "len"
        ):
            cmp_parent = parent_map.get(id(parent))
            if (
                isinstance(cmp_parent, ast.Compare)
                and cmp_parent.left is parent
                and len(cmp_parent.ops) == 1
                and len(cmp_parent.comparators) == 1
                and isinstance(cmp_parent.ops[0], (ast.NotEq, ast.Lt))
                and isinstance(cmp_parent.comparators[0], ast.Constant)
                and isinstance(cmp_parent.comparators[0].value, int)
                and not isinstance(cmp_parent.comparators[0].value, bool)
            ):
                len_checks.append((getattr(cmp_parent, "lineno", 0), cmp_parent.comparators[0].value))
        else:
            # Passed to argparse, sliced, iterated, or assigned to another variable -> do not guess.
            return []

    if not subscript_indices or not len_checks:
        return []
    max_idx = max(subscript_indices)
    if max_idx < 1:
        return []
    expected_len = max_idx + 1
    issues: list[str] = []
    for lineno, checked_n in len_checks:
        if checked_n > expected_len:
            issues.append(
                f"CLI sys.argv off-by-one bug at line {lineno} in '{target_file_display}': "
                f"'len(sys.argv)' is checked against {checked_n}, but the module only reads up to "
                f"'sys.argv[{max_idx}]' (sys.argv[0] is the script path, so {max_idx} CLI positional "
                f"argument(s) require len(sys.argv) == {expected_len}, NOT {checked_n}!)."
            )
    return issues


def _check_python_layer1(rel_path: str, text: str) -> tuple[ast.Module | None, list[str]]:
    """Compile and parse Python before checking its structure in diagnostic order."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            compile(text, rel_path, "exec", dont_inherit=True)
            tree = ast.parse(text, filename=rel_path)
    except SyntaxError as exc:
        line_info = f"line {exc.lineno}" if exc.lineno else "unknown line"
        return None, [f"Python SyntaxError at {line_info}: {exc.msg}"]
    except (ValueError, RecursionError) as exc:
        return None, [f"Python compilation failed: {exc}"]

    issues = _check_python_unbound_symbols(rel_path, text, tree)
    issues.extend(_check_python_tautological_comparisons(tree))
    issues.extend(_check_python_stale_for_vars_in_comprehensions(tree))
    issues.extend(_check_python_js_exports(tree, rel_path))
    issues.extend(_check_python_sys_argv_bounds(tree, rel_path))
    return tree, issues
