"""Check plan templates, reproducible hashes and pre-dispatch budget limits."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ai.bench.failures import BudgetExhaustedError, classify_failure
from ai.bench.plan import BenchPlan, CallBudget, load_plan

_ROOT = Path(__file__).resolve().parents[3]
_PLANS = _ROOT / "bench/plans"
_AXES = ("model", "prompt", "runtime", "design")


@pytest.fixture
def model_plan() -> dict:
    return json.loads((_PLANS / "model.json").read_text(encoding="utf-8"))


def _write_plan(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_templates_match_schema_and_change_only_the_named_axis() -> None:
    schema_path = _ROOT / "config/schemas/bench-plan.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    shared = []
    assert {path.stem for path in _PLANS.glob("*.json")} == set(_AXES)
    for axis in _AXES:
        path = _PLANS / f"{axis}.json"
        load_plan(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        validator.validate(data)
        assert data.pop("axis") == axis
        candidate = data.pop("candidate")
        reference = data["reference"][axis]
        assert set(candidate) == set(reference)
        assert sum(candidate[key] != reference[key] for key in reference) == 1
        shared.append(data)
    assert all(template == shared[0] for template in shared)


def test_canonical_json_binds_pins_and_resolves_budget_defaults(
    tmp_path: Path, model_plan: dict
) -> None:
    path = tmp_path / "plan.json"
    standard = load_plan(_write_plan(path, model_plan))
    assert standard.max_calls == 120
    assert standard.max_usd == 0
    assert standard.plan_sha256 == hashlib.sha256(standard.canonical_json).hexdigest()
    document = json.loads(standard.canonical_json)
    assert document["max_calls"] == 120
    assert document["max_usd"] == 0
    reversed_fields = dict(reversed(list(document.items())))
    reversed_fields["max_usd"] = -0.0
    path.write_text(json.dumps(reversed_fields, indent=4), encoding="utf-8")
    assert load_plan(path) == standard

    document["glossary_sha256"] = "f" * 64
    assert load_plan(_write_plan(path, document)).plan_sha256 != standard.plan_sha256

    smoke = load_plan(_write_plan(path, {**model_plan, "suite": "smoke"}))
    assert smoke.max_calls == 30


@pytest.mark.parametrize(
    "invalid",
    [
        {"axis": "other"},
        {"repeat": True},
        {"profile": "tuned"},
        {"glossary_sha256": "unpinned"},
        {"max_calls": -1},
        {"max_calls": True},
        {"max_usd": -1},
        {"max_usd": "1"},
        {"max_usd": float("nan")},
        {"max_usd": float("inf")},
        {"allow_paid_api": True},
        {"candidate": {"id": "other-model", "effort": "low", "segmenter_version": "other"}},
        {"candidate": {"id": "other-model", "effort": "low", "glossary_sha256": "f" * 64}},
        {"candidate": {"id": "gemini-4-hydrogen", "effort": "low"}},
    ],
)
def test_rejects_invalid_plans(tmp_path: Path, model_plan: dict, invalid: dict) -> None:
    path = _write_plan(tmp_path / "plan.json", {**model_plan, **invalid})
    with pytest.raises(ValueError):
        load_plan(path)


def test_rejects_duplicate_keys(tmp_path: Path, model_plan: dict) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(model_plan)[:-1] + ', "axis": "model"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate key"):
        load_plan(path)


def test_cli_budget_stops_before_next_call(tmp_path: Path, model_plan: dict) -> None:
    plan = load_plan(_write_plan(tmp_path / "plan.json", {**model_plan, "max_calls": 2}))
    budget = CallBudget(plan)
    for _ in range(2):
        budget.reserve_cli_call()
    assert budget.calls_used == 2
    assert not budget.budget_exhausted
    with pytest.raises(BudgetExhaustedError) as denied:
        budget.reserve_cli_call()
    failure = classify_failure(denied.value)
    assert failure is not None
    assert failure.failure_class == "budget_exhausted"
    assert budget.budget_exhausted
    assert budget.calls_used == 2


def test_api_budget_defaults_to_zero(tmp_path: Path, model_plan: dict) -> None:
    budget = CallBudget(load_plan(_write_plan(tmp_path / "plan.json", model_plan)))
    with pytest.raises(BudgetExhaustedError):
        budget.reserve_api_call(Decimal("0.01"))
    assert budget.usd_reserved == 0


def test_paid_budget_requires_consent_and_reserves_exactly(
    tmp_path: Path, model_plan: dict
) -> None:
    path = _write_plan(tmp_path / "plan.json", {**model_plan, "max_usd": 0.3})
    with pytest.raises(ValueError, match="requires allow_paid_api"):
        load_plan(path)
    plan = load_plan(path, allow_paid_api=True)
    with pytest.raises(ValueError, match="requires allow_paid_api"):
        BenchPlan(plan.canonical_json, plan.max_calls, plan.max_usd)
    path.write_bytes(plan.canonical_json.replace(b"0.3", b"30e-2"))
    assert load_plan(path, allow_paid_api=True) == plan

    budget = CallBudget(plan)
    budget.reserve_api_call(Decimal("0.1"))
    budget.reserve_api_call(Decimal("0.2"))
    assert budget.usd_reserved == Decimal("0.3")
    assert budget.calls_used == 0
    with pytest.raises(BudgetExhaustedError):
        budget.reserve_api_call(Decimal("0.000001"))
    assert budget.usd_reserved == Decimal("0.3")
    assert budget.budget_exhausted
    with pytest.raises(BudgetExhaustedError):
        budget.reserve_cli_call()
    assert budget.calls_used == 0


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity"])
def test_rejects_invalid_cost_ceiling(tmp_path: Path, model_plan: dict, value: str) -> None:
    budget = CallBudget(load_plan(_write_plan(tmp_path / "plan.json", model_plan)))
    with pytest.raises(ValueError, match="finite and positive"):
        budget.reserve_api_call(Decimal(value))
    assert not budget.budget_exhausted


def test_concurrent_reservations_share_a_single_cli_cap(tmp_path: Path, model_plan: dict) -> None:
    plan = load_plan(_write_plan(tmp_path / "plan.json", {**model_plan, "max_calls": 3}))
    budget = CallBudget(plan)

    def reserve(index: int) -> bool:
        try:
            budget.reserve_cli_call()
        except BudgetExhaustedError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = list(pool.map(reserve, range(20)))
    assert sum(admitted) == budget.calls_used == 3
    assert budget.budget_exhausted


def test_a_benchmark_plans_batches_with_the_framing_production_sends() -> None:
    from ai.adapters.providers._delimiter import segment_overhead
    from ai.bench.inputs import PRODUCTION_DESIGN, engine_config

    config = engine_config("prompt", PRODUCTION_DESIGN)

    assert config.separator_overhead == segment_overhead("segment_tags")
