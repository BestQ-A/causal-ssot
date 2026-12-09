"""Safe AST-validated expression evaluator and optional JS transpiler.

Used for declarative JSON ModelSpecs so project authors can define equations,
predicates, and templates with zero arbitrary code execution risk and with
parity between Python and offline HTML JavaScript evaluation.
"""

from __future__ import annotations

import ast
import json
import math
from typing import Any, Callable, Mapping

_SAFE_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "min": min,
    "max": max,
    "round": round,
    "int": int,
    "float": float,
    "bool": bool,
    "str": str,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "radians": math.radians,
    "degrees": math.degrees,
    "ceil": math.ceil,
    "floor": math.floor,
}

_JS_FUNC_MAP: dict[str, str] = {
    "abs": "Math.abs",
    "min": "Math.min",
    "max": "Math.max",
    "sqrt": "Math.sqrt",
    "log": "Math.log",
    "log10": "Math.log10",
    "exp": "Math.exp",
    "sin": "Math.sin",
    "cos": "Math.cos",
    "tan": "Math.tan",
    "asin": "Math.asin",
    "acos": "Math.acos",
    "atan": "Math.atan",
    "ceil": "Math.ceil",
    "floor": "Math.floor",
    "int": "Math.trunc",
    "float": "Number",
    "bool": "Boolean",
    "str": "String",
}

_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a**b,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: lambda a: +a,
    ast.USub: lambda a: -a,
    ast.Not: lambda a: not a,
}

_CMP_OPS: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


class UnsafeExpressionError(ValueError):
    """Raised when a declarative expression contains disallowed syntax or names."""


def _validate_ast(node: ast.AST, allowed_names: frozenset[str] | None) -> set[str]:
    referenced: set[str] = set()

    def _walk(cur: ast.AST) -> None:
        if isinstance(cur, ast.Expression):
            _walk(cur.body)
            return
        if isinstance(cur, ast.Constant):
            if not isinstance(cur.value, (int, float, bool, str, type(None))):
                raise UnsafeExpressionError(f"Unsupported constant type: {type(cur.value).__name__}")
            return
        if isinstance(cur, ast.Name):
            if cur.id.startswith("_"):
                raise UnsafeExpressionError(f"Private identifier disallowed: {cur.id!r}")
            if cur.id not in _SAFE_FUNCS:
                if allowed_names is not None and cur.id not in allowed_names:
                    raise UnsafeExpressionError(
                        f"Identifier {cur.id!r} is outside declared parent scope {sorted(allowed_names)}"
                    )
                referenced.add(cur.id)
            return
        if isinstance(cur, ast.BinOp):
            if type(cur.op) not in _BIN_OPS:
                raise UnsafeExpressionError(f"Unsupported binary operator: {type(cur.op).__name__}")
            _walk(cur.left)
            _walk(cur.right)
            return
        if isinstance(cur, ast.UnaryOp):
            if type(cur.op) not in _UNARY_OPS:
                raise UnsafeExpressionError(f"Unsupported unary operator: {type(cur.op).__name__}")
            _walk(cur.operand)
            return
        if isinstance(cur, ast.BoolOp):
            if not isinstance(cur.op, (ast.And, ast.Or)):
                raise UnsafeExpressionError(f"Unsupported boolean operator: {type(cur.op).__name__}")
            for val in cur.values:
                _walk(val)
            return
        if isinstance(cur, ast.Compare):
            _walk(cur.left)
            for op, comp in zip(cur.ops, cur.comparators):
                if type(op) not in _CMP_OPS:
                    raise UnsafeExpressionError(f"Unsupported comparator: {type(op).__name__}")
                _walk(comp)
            return
        if isinstance(cur, ast.IfExp):
            _walk(cur.test)
            _walk(cur.body)
            _walk(cur.orelse)
            return
        if isinstance(cur, (ast.Tuple, ast.List)):
            for elt in cur.elts:
                _walk(elt)
            return
        if isinstance(cur, ast.Dict):
            for k, v in zip(cur.keys, cur.values):
                if k is None:
                    raise UnsafeExpressionError("Dict unpacking is disallowed")
                _walk(k)
                _walk(v)
            return
        if isinstance(cur, ast.Subscript):
            _walk(cur.value)
            _walk(cur.slice)
            return
        if isinstance(cur, ast.Call):
            if not isinstance(cur.func, ast.Name) or cur.func.id not in _SAFE_FUNCS:
                raise UnsafeExpressionError("Only whitelisted math/builtin functions may be called")
            if cur.keywords:
                raise UnsafeExpressionError("Keyword arguments are disallowed in safe expressions")
            for arg in cur.args:
                _walk(arg)
            return
        raise UnsafeExpressionError(f"Disallowed AST construct: {type(cur).__name__}")

    _walk(node)
    return referenced


def _eval_node(node: ast.AST, scope: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, scope)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in scope:
            return scope[node.id]
        if node.id in _SAFE_FUNCS:
            return _SAFE_FUNCS[node.id]
        raise KeyError(f"Variable {node.id!r} not found in parent scope")
    if isinstance(node, ast.BinOp):
        return _BIN_OPS[type(node.op)](_eval_node(node.left, scope), _eval_node(node.right, scope))
    if isinstance(node, ast.UnaryOp):
        return _UNARY_OPS[type(node.op)](_eval_node(node.operand, scope))
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for val in node.values:
                result = _eval_node(val, scope)
                if not result:
                    return result
            return result
        result = False
        for val in node.values:
            result = _eval_node(val, scope)
            if result:
                return result
        return result
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, scope)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node(comp, scope)
            if not _CMP_OPS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval_node(node.body, scope) if _eval_node(node.test, scope) else _eval_node(node.orelse, scope)
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(elt, scope) for elt in node.elts)
    if isinstance(node, ast.List):
        return [_eval_node(elt, scope) for elt in node.elts]
    if isinstance(node, ast.Dict):
        return {_eval_node(k, scope): _eval_node(v, scope) for k, v in zip(node.keys, node.values) if k is not None}
    if isinstance(node, ast.Subscript):
        return _eval_node(node.value, scope)[_eval_node(node.slice, scope)]
    if isinstance(node, ast.Call):
        fn = _SAFE_FUNCS[node.func.id]  # type: ignore[union-attr]
        args = [_eval_node(arg, scope) for arg in node.args]
        return fn(*args)
    raise UnsafeExpressionError(f"Cannot evaluate AST node: {type(node).__name__}")


def compile_safe_expr(
    expr: str,
    *,
    allowed_names: tuple[str, ...] | frozenset[str] | None = None,
) -> Callable[[Mapping[str, Any]], Any]:
    """Compile a declarative expression into a parent-scope-isolated callable."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise UnsafeExpressionError(f"Invalid expression syntax {expr!r}: {exc}") from exc
    allowed_set = frozenset(allowed_names) if allowed_names is not None else None
    _validate_ast(tree, allowed_set)

    def _fn(scope: Mapping[str, Any]) -> Any:
        return _eval_node(tree, scope)

    _fn.__doc__ = f"safe_expr({expr})"
    return _fn


def _ast_to_js(node: ast.AST) -> str:
    if isinstance(node, ast.Expression):
        return _ast_to_js(node.body)
    if isinstance(node, ast.Constant):
        if node.value is None:
            return "null"
        if isinstance(node.value, bool):
            return "true" if node.value else "false"
        return json.dumps(node.value, ensure_ascii=False)
    if isinstance(node, ast.Name):
        return f"p[{json.dumps(node.id)}]"
    if isinstance(node, ast.UnaryOp):
        inner = _ast_to_js(node.operand)
        if isinstance(node.op, ast.Not):
            return f"(!({inner}))"
        if isinstance(node.op, ast.USub):
            return f"(-({inner}))"
        return f"(+({inner}))"
    if isinstance(node, ast.BinOp):
        left = _ast_to_js(node.left)
        right = _ast_to_js(node.right)
        if isinstance(node.op, ast.Pow):
            return f"Math.pow({left}, {right})"
        if isinstance(node.op, ast.FloorDiv):
            return f"Math.floor(({left}) / ({right}))"
        op_map = {
            ast.Add: "+",
            ast.Sub: "-",
            ast.Mult: "*",
            ast.Div: "/",
            ast.Mod: "%",
        }
        return f"(({left}) {op_map[type(node.op)]} ({right}))"
    if isinstance(node, ast.BoolOp):
        sep = " && " if isinstance(node.op, ast.And) else " || "
        return "(" + sep.join(f"({_ast_to_js(v)})" for v in node.values) + ")"
    if isinstance(node, ast.Compare):
        parts: list[str] = []
        left = _ast_to_js(node.left)
        for op, comp in zip(node.ops, node.comparators):
            right = _ast_to_js(comp)
            if isinstance(op, ast.Eq):
                parts.append(f"(({left}) === ({right}))")
            elif isinstance(op, ast.NotEq):
                parts.append(f"(({left}) !== ({right}))")
            elif isinstance(op, ast.Lt):
                parts.append(f"(({left}) < ({right}))")
            elif isinstance(op, ast.LtE):
                parts.append(f"(({left}) <= ({right}))")
            elif isinstance(op, ast.Gt):
                parts.append(f"(({left}) > ({right}))")
            elif isinstance(op, ast.GtE):
                parts.append(f"(({left}) >= ({right}))")
            elif isinstance(op, ast.In):
                parts.append(f"(Array.isArray({right}) ? ({right}).includes({left}) : String({right}).includes(String({left})))")
            elif isinstance(op, ast.NotIn):
                parts.append(f"(!(Array.isArray({right}) ? ({right}).includes({left}) : String({right}).includes(String({left}))))")
            left = right
        return "(" + " && ".join(parts) + ")"
    if isinstance(node, ast.IfExp):
        return f"(({_ast_to_js(node.test)}) ? ({_ast_to_js(node.body)}) : ({_ast_to_js(node.orelse)}))"
    if isinstance(node, (ast.Tuple, ast.List)):
        return "[" + ", ".join(_ast_to_js(elt) for elt in node.elts) + "]"
    if isinstance(node, ast.Dict):
        pairs = []
        for k, v in zip(node.keys, node.values):
            if k is None:
                raise UnsafeExpressionError("Dict unpacking is unsupported in JS")
            pairs.append(f"[{_ast_to_js(k)}]: {_ast_to_js(v)}")
        return "({" + ", ".join(pairs) + "})"
    if isinstance(node, ast.Subscript):
        return f"({_ast_to_js(node.value)})[{_ast_to_js(node.slice)}]"
    if isinstance(node, ast.Call):
        fn_name = node.func.id  # type: ignore[union-attr]
        args = [_ast_to_js(arg) for arg in node.args]
        if fn_name == "round":
            if len(args) == 1:
                return f"Math.round({args[0]})"
            if len(args) == 2:
                return f"(Math.round(({args[0]}) * Math.pow(10, {args[1]})) / Math.pow(10, {args[1]}))"
        if fn_name == "radians":
            return f"(({args[0]}) * Math.PI / 180)"
        if fn_name == "degrees":
            return f"(({args[0]}) * 180 / Math.PI)"
        if fn_name in _JS_FUNC_MAP:
            return f"{_JS_FUNC_MAP[fn_name]}({', '.join(args)})"
        raise UnsafeExpressionError(f"Function {fn_name!r} has no JS mapping")
    raise UnsafeExpressionError(f"Unsupported AST construct for JS: {type(node).__name__}")


def expr_to_js(expr: str, *, allowed_names: tuple[str, ...] | frozenset[str] | None = None) -> str:
    """Transpile a validated safe expression to a JS expression taking scope object `p`."""
    tree = ast.parse(expr, mode="eval")
    allowed_set = frozenset(allowed_names) if allowed_names is not None else None
    _validate_ast(tree, allowed_set)
    return _ast_to_js(tree)
