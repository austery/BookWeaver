"""Load checkout benchmark plans and reserve call budgets before dispatch."""

from __future__ import annotations

import hashlib
import json
from dataclasses import InitVar, dataclass
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal
from fractions import Fraction
from functools import cache
from pathlib import Path
from threading import Lock
from typing import Never

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from ai.bench.failures import BudgetExhaustedError

_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "config/schemas/bench-plan.schema.json"
_DEFAULT_MAX_CALLS = {"smoke": 30, "standard": 120}


@cache
def _validator(path: Path) -> Draft202012Validator:
    schema = json.loads(path.read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key in benchmark plan")
        result[key] = value
    return result


def _reject_constant(value: str) -> Never:
    raise ValueError(f"Invalid JSON number: {value}")


def _canonical_json(data: dict[str, object]) -> bytes:
    # Emit USD amounts as JSON numbers without a float round trip.
    fields = []
    for key, value in sorted(data.items()):
        if isinstance(value, Decimal):
            precision = len(value.as_tuple().digits)
            encoded = str(value.normalize(Context(prec=precision, Emax=MAX_EMAX, Emin=MIN_EMIN)))
        else:
            encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
        fields.append(f"{json.dumps(key)}:{encoded}")
    return ("{" + ",".join(fields) + "}").encode("utf-8")


@dataclass(frozen=True)
class BenchPlan:
    """Validated plan with defaults applied and its canonical UTF-8 JSON bytes."""

    canonical_json: bytes
    max_calls: int
    max_usd: Decimal
    allow_paid_api: InitVar[bool] = False

    def __post_init__(self, allow_paid_api: bool) -> None:
        if self.max_usd > 0 and allow_paid_api is not True:
            raise ValueError("Positive max_usd requires allow_paid_api")

    @property
    def plan_sha256(self) -> str:
        return hashlib.sha256(self.canonical_json).hexdigest()


def load_plan(
    path: Path, *, allow_paid_api: bool = False, schema_path: Path = _SCHEMA_PATH
) -> BenchPlan:
    """Load a single-axis comparison. Paid consent comes from the caller."""
    data = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_keys,
        parse_float=Decimal,
        parse_constant=_reject_constant,
    )
    return validate_plan(data, allow_paid_api=allow_paid_api, schema_path=schema_path)


def validate_plan(
    data: object, *, allow_paid_api: bool = False, schema_path: Path = _SCHEMA_PATH
) -> BenchPlan:
    """Validate and canonicalize a decoded or newly composed plan."""
    try:
        _validator(schema_path).validate(data)
    except ValidationError as exc:
        raise ValueError(f"Invalid benchmark plan at {exc.json_path} ({exc.validator})") from exc

    data = dict(data)
    axis = data["axis"]
    if data["reference"][axis] == data["candidate"]:
        raise ValueError(f"Candidate must change the {axis} axis")

    data.setdefault("max_calls", _DEFAULT_MAX_CALLS[data["suite"]])
    max_usd = Decimal(data.setdefault("max_usd", 0))
    data["max_usd"] = max_usd = Decimal(0) if max_usd.is_zero() else max_usd
    if "api_call_ceiling_usd" in data:
        data["api_call_ceiling_usd"] = Decimal(data["api_call_ceiling_usd"])
    return BenchPlan(
        _canonical_json(data), data["max_calls"], max_usd, allow_paid_api=allow_paid_api
    )


class CallBudget:
    """Reserve each call or retry before dispatch, using a validated plan.

    Metered calls reserve a cost ceiling in USD. Reservations remain charged
    to the budget when a call fails. The first denial stops further dispatch.
    Share one budget across all chapters and both sides of the comparison.
    """

    def __init__(self, plan: BenchPlan) -> None:
        self._plan = plan
        self._usd_limit = Fraction(plan.max_usd)
        self._calls_used = 0
        self._usd_reserved = Fraction(0)
        self._budget_exhausted = False
        self._lock = Lock()

    @property
    def calls_used(self) -> int:
        return self._calls_used

    @property
    def usd_reserved(self) -> Fraction:
        return self._usd_reserved

    @property
    def budget_exhausted(self) -> bool:
        return self._budget_exhausted

    def reserve_cli_call(self) -> None:
        """Count an attempted subscription CLI call."""
        with self._lock:
            if self._budget_exhausted or self._calls_used >= self._plan.max_calls:
                self._deny()
            self._calls_used += 1

    def reserve_api_call(self, upper_bound_usd: Decimal) -> None:
        """Reserve the maximum cost of an attempted metered API call."""
        if not upper_bound_usd.is_finite() or upper_bound_usd <= 0:
            raise ValueError("Metered call cost ceiling must be finite and positive")
        with self._lock:
            total = self._usd_reserved + Fraction(upper_bound_usd)
            if self._budget_exhausted or total > self._usd_limit:
                self._deny()
            self._usd_reserved = total

    def _deny(self) -> Never:
        self._budget_exhausted = True
        raise BudgetExhaustedError("Benchmark call budget exhausted")
