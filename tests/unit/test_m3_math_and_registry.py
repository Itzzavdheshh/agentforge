"""Unit and adversarial injection/DoS tests for M3 primitive math & CapabilityRegistry."""

from __future__ import annotations

import math

import pytest
from pydantic import SecretStr

from agentforge.config import Settings
from agentforge.tools.math_eval import (
    MathEvaluationError,
    UnsafeExpressionError,
    evaluate_math_batch,
    evaluate_math_expression,
)
from agentforge.tools.registry import (
    CapabilityContext,
    CapabilityDescriptor,
    CapabilityDisabledError,
    CapabilityError,
    CapabilityInputError,
    MathEvalInput,
    UnknownCapabilityError,
    create_default_registry,
)


def test_math_evaluator_deterministic_formulas_and_variables() -> None:
    res = evaluate_math_expression(
        "round(sqrt(a**2 + b**2) * log10(scale) + pi / 2, 4)",
        variables={"a": 3, "b": 4.0, "scale": 100},
    )
    expected = round(math.sqrt(25.0) * math.log10(100.0) + math.pi / 2.0, 4)
    assert res.value == pytest.approx(expected)
    assert res.formatted_value == str(expected)
    assert res.node_count > 5

    agg = evaluate_math_expression("sum(x, y, max(2, 8), min(-1, 5))", variables={"x": 1, "y": 2})
    assert agg.value == 10.0
    assert agg.formatted_value == "10"

    batch = evaluate_math_batch(["1 + 2", "x * 3", "floor(e)"], variables={"x": 4})
    assert [item.formatted_value for item in batch] == ["3", "12", "2"]


@pytest.mark.parametrize(
    "bad_expr",
    [
        "__import__('os').system('echo pwned')",
        "().__class__.__mro__[1].__subclasses__()",
        "open('/etc/passwd').read()",
        "(1).bit_length()",
        "(lambda x: x + 1)(5)",
        "[x for x in range(5)]",
        "{x: x for x in [1, 2]}",
        "(z := 5)",
        "round(1.23, ndigits=1)",
        "eval('2 + 2')",
        "9**9**9",
        "2**1000",
        "'hello' + 'world'",
        "True + 1",
        "math.sqrt(4)",
        "unknown_var + 1",
        "1 < 2",
        "1 if True else 2",
    ],
)
def test_math_evaluator_rejects_code_injection_and_dos(bad_expr: str) -> None:
    with pytest.raises(MathEvaluationError):
        evaluate_math_expression(bad_expr)


def test_math_evaluator_bounds_length_depth_zero_div_and_vars() -> None:
    small = Settings(math_max_expr_length=20, math_max_ast_nodes=8, math_max_ast_depth=4)
    with pytest.raises(UnsafeExpressionError):
        evaluate_math_expression("1 + 2 + 3 + 4 + 5", settings=small)
    with pytest.raises(UnsafeExpressionError):
        evaluate_math_expression("-(+(+(+(1))))", settings=small)
    with pytest.raises(MathEvaluationError):
        evaluate_math_expression("10 / 0")
    with pytest.raises(MathEvaluationError):
        evaluate_math_expression("(-2) ** 0.5")
    with pytest.raises(MathEvaluationError):
        evaluate_math_expression("log(-1)")
    with pytest.raises(UnsafeExpressionError):
        evaluate_math_expression("pi + 1", variables={"pi": 3.0})
    with pytest.raises(UnsafeExpressionError):
        evaluate_math_expression("x + 1", variables={"x": True})
    with pytest.raises(UnsafeExpressionError):
        evaluate_math_expression("1234567890 + 1234567890", settings=small)
    with pytest.raises(MathEvaluationError):
        evaluate_math_expression("x + 1", variables={"x": float("inf")})
    with pytest.raises(MathEvaluationError):
        evaluate_math_expression("x + 1", variables={"x": float("nan")})


async def test_capability_registry_policy_validation_and_invocation() -> None:
    reg_no_search = create_default_registry(Settings(tavily_api_key=None))
    names = [d.name for d in reg_no_search.list_descriptors(include_disabled=True)]
    assert names == ["evaluate_math", "fetch_url", "read_stored_source", "web_search"]
    enabled_names = [s["name"] for s in reg_no_search.export_json_schemas(only_enabled=True)]
    assert enabled_names == ["evaluate_math", "fetch_url", "read_stored_source"]

    # No dangerous shell/code execution tools exist or can be registered.
    for forbidden in ("bash", "shell", "exec_python", "run_command", "write_file"):
        assert reg_no_search.get(forbidden) is None
        with pytest.raises(CapabilityError):

            async def _noop(_args: object, _ctx: CapabilityContext) -> dict[str, object]:
                return {}

            reg_no_search.register(
                CapabilityDescriptor(
                    name=forbidden,
                    description="forbidden",
                    risk_level="high",
                    requires_secret=None,
                    enabled=True,
                    input_model=MathEvalInput,
                    handler=_noop,
                )
            )

    with pytest.raises(UnknownCapabilityError):
        await reg_no_search.invoke("nonexistent_tool", {})

    with pytest.raises(CapabilityDisabledError):
        await reg_no_search.invoke("web_search", {"query": "solar pricing"})

    with pytest.raises(CapabilityInputError):
        await reg_no_search.invoke("evaluate_math", {"expression": "1+1", "unexpected": 9})

    res = await reg_no_search.invoke(
        "evaluate_math", {"expression": "sqrt(a) * 2", "variables": {"a": 9}}
    )
    assert res.ok is True
    assert res.output["value"] == pytest.approx(6.0)

    # With Tavily secret set, web_search becomes enabled in metadata (key never exported).
    reg_with_search = create_default_registry(
        Settings(tavily_api_key=SecretStr("tvly-test-key-1234567890"))
    )
    exported = reg_with_search.export_json_schemas(only_enabled=True)
    assert any(s["name"] == "web_search" for s in exported)
    assert "tvly-test-key" not in str(exported)
