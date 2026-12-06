"""Failure attribution keeps terminal and recovered evidence distinct."""

import pytest

from ai.bench.failures import (
    BudgetExhaustedError,
    Failure,
    attribute_failures,
    classify_failure,
)
from ai.bench.graders import grade_non_empty, grade_omission
from ai.ports.provider import (
    OutputTruncatedError,
    ProviderAuthenticationError,
    ProviderQuotaError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    RateLimitError,
    TranslationError,
)
from ai.ports.source import TranslatedSegment


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ProviderUnavailableError("runtime"), Failure("runtime")),
        (ProviderTimeoutError("timeout"), Failure("runtime")),
        (RateLimitError("rate"), Failure("runtime")),
        (ProviderQuotaError("quota"), Failure("runtime", "quota")),
        (TimeoutError(), Failure("runtime")),
        (ConnectionError(), Failure("runtime")),
        (TranslationError("missing ids"), Failure("output_contract")),
        (OutputTruncatedError("token cap"), Failure("output_contract")),
        (BudgetExhaustedError("benchmark call limit"), Failure("budget_exhausted")),
        (ProviderAuthenticationError("login"), Failure("environment")),
        (FileNotFoundError("fixture"), Failure("environment")),
        (ValueError("unknown"), Failure("unmapped")),
    ],
)
def test_classify_exception(error: Exception, expected: Failure) -> None:
    assert classify_failure(error) == expected


def test_classify_grader_results() -> None:
    assert classify_failure(grade_non_empty([])) is None
    assert classify_failure(grade_non_empty([TranslatedSegment("a", "Yes.", "")])) == Failure(
        "output_contract"
    )
    normal = [TranslatedSegment(str(index), "x" * 300, "中" * 300) for index in range(2)]
    omitted = grade_omission([*normal, TranslatedSegment("omitted", "x" * 300, "中")])
    assert classify_failure(omitted) == Failure("content_check")


def test_split_recovery_keeps_contributing_classes_in_attempt_order() -> None:
    attempts = [TranslationError(), None, ProviderUnavailableError(), TranslationError()]
    result = attribute_failures(attempts, terminal=grade_non_empty([]))
    assert result.terminal is None
    assert result.contributing_classes == ("output_contract", "runtime")


def test_terminal_failure_preserves_subcode_and_prior_classes() -> None:
    result = attribute_failures(
        [ValueError(), BudgetExhaustedError()], terminal=ProviderQuotaError()
    )
    assert result.terminal == Failure("runtime", "quota")
    assert result.contributing_classes == ("unmapped", "budget_exhausted", "runtime")
