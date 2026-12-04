"""A tiny, safe expression evaluator for plot functions.

Agent-provided formulas (``"sin(x) * exp(-x/3)"``) must never reach ``eval``.
Only a whitelisted AST is accepted: numbers, ``x``, ``+ - * / ** %``,
unary ``+ -``, comparisons and a fixed set of math functions.
"""

from __future__ import annotations

import ast
import math
from typing import Any, Callable

_FUNCS: dict[str, Callable[..., float]] = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "atan2": math.atan2,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "exp": math.exp,
    "log": math.log,
    "log2": math.log2,
    "log10": math.log10,
    "sqrt": math.sqrt,
    "abs": abs,
    "min": min,
    "max": max,
    "floor": math.floor,
    "ceil": math.ceil,
    "round": round,
    "pow": math.pow,
    "sign": lambda v: (v > 0) - (v < 0),
    "clamp": lambda v, lo, hi: max(lo, min(hi, v)),
}

_CONSTS: dict[str, float] = {"pi": math.pi, "e": math.e, "tau": math.tau}

_BIN_OPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.Pow: lambda a, b: a**b,
    ast.Mod: lambda a, b: a % b,
    ast.FloorDiv: lambda a, b: a // b,
}

_CMP_OPS = {
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
}


class ExpressionError(ValueError):
    pass


def _eval(node: ast.AST, x: float) -> Any:
    if isinstance(node, ast.Expression):
        return _eval(node.body, x)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ExpressionError("only numeric constants are allowed")
        return float(node.value)
    if isinstance(node, ast.Name):
        if node.id == "x":
            return x
        if node.id in _CONSTS:
            return _CONSTS[node.id]
        raise ExpressionError(f"unknown name {node.id!r} (only 'x' and math constants)")
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        result = _BIN_OPS[type(node.op)](_eval(node.left, x), _eval(node.right, x))
        if isinstance(result, complex):
            raise ExpressionError("expression produced a complex number")
        return result
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, x)
        if isinstance(node.op, ast.USub):
            return -value
        if isinstance(node.op, ast.UAdd):
            return +value
        raise ExpressionError("only unary +/- are allowed")
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        name = node.func.id
        if name not in _FUNCS:
            raise ExpressionError(f"function {name!r} is not allowed")
        if node.keywords:
            raise ExpressionError("keyword arguments are not allowed")
        return _FUNCS[name](*[_eval(arg, x) for arg in node.args])
    if isinstance(node, ast.Compare):
        left = _eval(node.left, x)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval(comparator, x)
            if type(op) not in _CMP_OPS:
                raise ExpressionError("comparison operator not allowed")
            if not _CMP_OPS[type(op)](left, right):
                return 0.0
            left = right
        return 1.0
    if isinstance(node, ast.IfExp):
        return _eval(node.body, x) if _eval(node.test, x) else _eval(node.orelse, x)
    raise ExpressionError(f"unsupported expression element: {type(node).__name__}")


def compile_expression(source: str) -> Callable[[float], float]:
    """Compile ``source`` once; the result is evaluated per sample.

    Both ``**`` and the mathematical ``^`` are accepted for exponentiation.
    """
    if not isinstance(source, str) or not source.strip():
        raise ExpressionError("expression must be a non-empty string")
    source = source.replace("^", "**")
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as exc:
        raise ExpressionError(f"cannot parse expression {source!r}: {exc.msg}") from exc
    # Fail fast on unsupported constructs so agents learn immediately.
    call_names = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    allowed_names = set(_CONSTS) | call_names | {"x"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            raise ExpressionError("attribute access is not allowed in expressions")
        if isinstance(node, ast.Lambda):
            raise ExpressionError("lambda is not allowed in expressions")
        if isinstance(node, ast.Name) and node.id not in allowed_names:
            raise ExpressionError(f"unknown name {node.id!r}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS:
                name = getattr(node.func, "id", type(node.func).__name__)
                raise ExpressionError(f"function {name!r} is not allowed")
            if node.keywords:
                raise ExpressionError("keyword arguments are not allowed")

    return lambda x: float(_eval(tree, x))


def sample_expression(
    source: str, start: float, end: float, samples: int
) -> list[tuple[float, float]]:
    """Sample ``source`` over ``[start, end]``; non-finite points are skipped."""
    func = compile_expression(source)
    if samples < 2:
        raise ExpressionError("samples must be >= 2")
    if not start < end:
        raise ExpressionError("plot domain must satisfy start < end")
    points: list[tuple[float, float]] = []
    for i in range(samples):
        x = start + (end - start) * i / (samples - 1)
        try:
            y = func(x)
        except (ValueError, ZeroDivisionError, OverflowError):
            continue
        if math.isfinite(y):
            points.append((x, y))
    if not points:
        raise ExpressionError("expression produced no finite points on the given domain")
    return points
