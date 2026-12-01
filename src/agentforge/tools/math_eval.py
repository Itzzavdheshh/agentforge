"""Deterministic primitive-only AST numeric evaluator (zero eval/exec or object access)."""

from __future__ import annotations

import ast
import math
import operator
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from agentforge.config import Settings

Numeric = int | float


class MathEvaluationError(ValueError):
    """Raised when a math expression cannot be safely or validly evaluated."""


class UnsafeExpressionError(MathEvaluationError):
    """Raised when an expression violates primitive-only AST safety or DoS bounds."""


@dataclass(frozen=True, slots=True)
class MathEvaluationResult:
    """Structured deterministic output from `evaluate_math_expression`."""

    expression: str
    value: float
    formatted_value: str
    elapsed_ms: float
    node_count: int


_BINARY_OPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_MATH_CONSTANTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
    "tau": math.tau,
}


def _safe_sum(*args: float) -> float:
    return float(math.fsum(args))


def _safe_round(value: float, digits: float = 0.0) -> float:
    if not math.isfinite(digits) or abs(digits) > 15 or digits != int(digits):
        raise MathEvaluationError("round() digits must be an integer in [-15, 15].")
    return float(round(value, int(digits)))


def _safe_min(*args: float) -> float:
    return float(min(args))


def _safe_max(*args: float) -> float:
    return float(max(args))


@dataclass(frozen=True, slots=True)
class _FuncSpec:
    fn: Callable[..., float]
    min_args: int
    max_args: int


def _wrap_unary(fn: Callable[[float], float | int]) -> _FuncSpec:
    def _call(x: float) -> float:
        return float(fn(x))

    return _FuncSpec(fn=_call, min_args=1, max_args=1)


_SAFE_FUNCTIONS: dict[str, _FuncSpec] = {
    "abs": _wrap_unary(abs),
    "sqrt": _wrap_unary(math.sqrt),
    "log": _wrap_unary(math.log),
    "log10": _wrap_unary(math.log10),
    "log2": _wrap_unary(math.log2),
    "exp": _wrap_unary(math.exp),
    "floor": _wrap_unary(math.floor),
    "ceil": _wrap_unary(math.ceil),
    "sin": _wrap_unary(math.sin),
    "cos": _wrap_unary(math.cos),
    "tan": _wrap_unary(math.tan),
    "round": _FuncSpec(fn=_safe_round, min_args=1, max_args=2),
    "min": _FuncSpec(fn=_safe_min, min_args=1, max_args=16),
    "max": _FuncSpec(fn=_safe_max, min_args=1, max_args=16),
    "sum": _FuncSpec(fn=_safe_sum, min_args=1, max_args=16),
}

_ALLOWED_AST_TYPES: tuple[type[ast.AST], ...] = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Name,
    ast.Call,
    ast.Load,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.UAdd,
    ast.USub,
)


def _validate_primitive_number(
    raw: object, *, max_abs: float, label: str = "number"
) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise UnsafeExpressionError(f"{label} must be a primitive int or float.")
    if isinstance(raw, int) and raw.bit_length() > 64:
        raise UnsafeExpressionError(f"{label} exceeds 64-bit integer safety limit.")
    num = float(raw)
    if not math.isfinite(num):
        raise MathEvaluationError(f"{label} must be finite.")
    if abs(num) > max_abs:
        raise UnsafeExpressionError(f"{label} magnitude exceeds safety bound ({max_abs}).")
    return num


def _check_ast_safety(
    node: ast.AST,
    *,
    max_nodes: int,
    max_depth: int,
) -> int:
    count = 0
    stack: list[tuple[ast.AST, int]] = [(node, 1)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise UnsafeExpressionError(f"Expression AST exceeds max depth of {max_depth}.")
        count += 1
        if count > max_nodes:
            raise UnsafeExpressionError(f"Expression AST exceeds max node count of {max_nodes}.")
        if not isinstance(cur, _ALLOWED_AST_TYPES):
            raise UnsafeExpressionError(
                f"Disallowed syntax element in math expression: {type(cur).__name__}"
            )
        if isinstance(cur, ast.Call):
            if not isinstance(cur.func, ast.Name):
                raise UnsafeExpressionError(
                    "Only direct whitelisted math function calls are allowed."
                )
            if cur.keywords:
                raise UnsafeExpressionError("Keyword arguments are not permitted in math calls.")
            if cur.func.id not in _SAFE_FUNCTIONS:
                raise UnsafeExpressionError(f"Function '{cur.func.id}' is not whitelisted.")
        for child in ast.iter_child_nodes(cur):
            stack.append((child, depth + 1))
    return count


def _eval_node(
    node: ast.AST,
    *,
    env: dict[str, float],
    max_exponent: int,
    max_abs: float,
) -> float:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env=env, max_exponent=max_exponent, max_abs=max_abs)

    if isinstance(node, ast.Constant):
        return _validate_primitive_number(node.value, max_abs=max_abs, label="constant")

    if isinstance(node, ast.Name):
        if node.id not in env:
            raise UnsafeExpressionError(f"Unknown or unpermitted identifier: '{node.id}'.")
        return env[node.id]

    if isinstance(node, ast.UnaryOp):
        op_fn = _UNARY_OPS.get(type(node.op))
        if op_fn is None:
            raise UnsafeExpressionError(f"Unsupported unary operator: {type(node.op).__name__}")
        val = _eval_node(node.operand, env=env, max_exponent=max_exponent, max_abs=max_abs)
        return _validate_primitive_number(op_fn(val), max_abs=max_abs)

    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, env=env, max_exponent=max_exponent, max_abs=max_abs)
        right = _eval_node(node.right, env=env, max_exponent=max_exponent, max_abs=max_abs)

        if isinstance(node.op, ast.Pow):
            if abs(right) > max_exponent:
                raise UnsafeExpressionError(
                    f"Exponent magnitude {right} exceeds limit ({max_exponent})."
                )
            if left == 0.0 and right < 0.0:
                raise MathEvaluationError("Zero cannot be raised to a negative power.")
            if left < 0.0 and right != int(right):
                raise MathEvaluationError("Fractional power of a negative base is non-real.")
            try:
                raw_res = left**right
            except OverflowError as exc:
                raise UnsafeExpressionError("Exponentiation overflowed numeric limit.") from exc
            return _validate_primitive_number(raw_res, max_abs=max_abs, label="power_result")

        if isinstance(node.op, ast.Div | ast.FloorDiv | ast.Mod) and right == 0.0:
            raise MathEvaluationError("Division or modulo by zero.")

        bin_fn = _BINARY_OPS.get(type(node.op))
        if bin_fn is None:
            raise UnsafeExpressionError(f"Unsupported binary operator: {type(node.op).__name__}")
        try:
            res = bin_fn(left, right)
        except OverflowError as exc:
            raise UnsafeExpressionError("Arithmetic operation overflowed.") from exc
        return _validate_primitive_number(res, max_abs=max_abs, label="result")

    if isinstance(node, ast.Call):
        assert isinstance(node.func, ast.Name)
        spec = _SAFE_FUNCTIONS[node.func.id]
        if not (spec.min_args <= len(node.args) <= spec.max_args):
            raise MathEvaluationError(
                f"Function '{node.func.id}' expects {spec.min_args}..{spec.max_args} args."
            )
        args = [
            _eval_node(arg, env=env, max_exponent=max_exponent, max_abs=max_abs)
            for arg in node.args
        ]
        try:
            out = spec.fn(*args)
        except (ValueError, OverflowError) as exc:
            raise MathEvaluationError(f"Math domain error in {node.func.id}(): {exc}") from exc
        return _validate_primitive_number(out, max_abs=max_abs, label=f"{node.func.id}_result")

    raise UnsafeExpressionError(f"Disallowed AST node: {type(node).__name__}")


def _format_number(value: float) -> str:
    if value == 0.0:
        return "0"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.12g}"


def evaluate_math_expression(
    expression: str,
    *,
    variables: Mapping[str, Numeric] | None = None,
    settings: Settings | None = None,
) -> MathEvaluationResult:
    """Safely evaluate a primitive numeric expression without dynamic code execution."""
    cfg = settings or Settings()
    cleaned = expression.strip()
    if not cleaned:
        raise MathEvaluationError("Math expression must not be empty.")
    if len(cleaned) > cfg.math_max_expr_length:
        raise UnsafeExpressionError(
            f"Math expression length {len(cleaned)} exceeds limit ({cfg.math_max_expr_length})."
        )

    env: dict[str, float] = dict(_MATH_CONSTANTS)
    if variables is not None:
        for name, val in variables.items():
            if not name.isidentifier() or name.startswith("_") or name in _SAFE_FUNCTIONS:
                raise UnsafeExpressionError(f"Invalid variable name: '{name}'.")
            if name in _MATH_CONSTANTS:
                raise UnsafeExpressionError(f"Cannot shadow built-in constant '{name}'.")
            env[name] = _validate_primitive_number(
                val, max_abs=cfg.math_max_abs_number, label=f"var:{name}"
            )

    started = time.monotonic()
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError as exc:
        raise MathEvaluationError(f"Invalid math syntax: {exc.msg}") from exc

    node_count = _check_ast_safety(
        tree,
        max_nodes=cfg.math_max_ast_nodes,
        max_depth=cfg.math_max_ast_depth,
    )
    value = _eval_node(
        tree,
        env=env,
        max_exponent=cfg.math_max_exponent,
        max_abs=cfg.math_max_abs_number,
    )
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 3)
    return MathEvaluationResult(
        expression=cleaned,
        value=value,
        formatted_value=_format_number(value),
        elapsed_ms=elapsed_ms,
        node_count=node_count,
    )


def evaluate_math_batch(
    expressions: list[str],
    *,
    variables: Mapping[str, Numeric] | None = None,
    settings: Settings | None = None,
) -> list[MathEvaluationResult]:
    """Deterministically evaluate an ordered list of primitive math expressions."""
    if not expressions or len(expressions) > 32:
        raise MathEvaluationError("Batch must contain between 1 and 32 expressions.")
    return [
        evaluate_math_expression(expr, variables=variables, settings=settings)
        for expr in expressions
    ]
