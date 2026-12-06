"""Classify offline evaluation evidence without changing production retry policy."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from ai.bench.graders import GraderClass, GraderResult
from ai.ports.provider import (
    OutputTruncatedError,
    ProviderAuthenticationError,
    ProviderQuotaError,
    ProviderUnavailableError,
    RateLimitError,
    TranslationError,
)

type FailureClass = GraderClass | Literal["runtime", "budget_exhausted", "environment", "unmapped"]
type Evidence = Exception | GraderResult | None


class BudgetExhaustedError(Exception):
    """The benchmark stopped before a call because its own budget was exhausted."""


@dataclass(frozen=True)
class Failure:
    """A failure category and optional machine-readable detail."""

    failure_class: FailureClass
    subcode: Literal["quota"] | None = None


@dataclass(frozen=True)
class FailureAttribution:
    """The terminal verdict and distinct failure classes in first-seen order."""

    terminal: Failure | None
    contributing_classes: tuple[FailureClass, ...]


def classify_failure(evidence: Evidence) -> Failure | None:
    """Classify an exception or grader result without copying error text."""
    if evidence is None:
        return None
    if isinstance(evidence, GraderResult):
        return None if evidence.passed else Failure(evidence.failure_class)
    if isinstance(evidence, ProviderQuotaError):
        return Failure("runtime", "quota")
    if isinstance(evidence, BudgetExhaustedError):
        return Failure("budget_exhausted")
    # The translation port currently uses the base error for framing, count and blank output.
    if isinstance(evidence, OutputTruncatedError) or type(evidence) is TranslationError:
        return Failure("output_contract")
    if isinstance(evidence, ProviderAuthenticationError):
        return Failure("environment")
    if isinstance(
        evidence, (ProviderUnavailableError, RateLimitError, TimeoutError, ConnectionError)
    ):
        return Failure("runtime")
    if isinstance(evidence, OSError):
        return Failure("environment")
    return Failure("unmapped")


def attribute_failures(
    attempts: Iterable[Evidence] = (), *, terminal: Evidence = None
) -> FailureAttribution:
    """Keep failures from prior attempts even if a split yields a successful terminal result."""
    contributing: dict[FailureClass, None] = {}
    for evidence in attempts:
        failure = classify_failure(evidence)
        if failure is not None:
            contributing[failure.failure_class] = None
    final = classify_failure(terminal)
    if final is not None:
        contributing[final.failure_class] = None
    return FailureAttribution(final, tuple(contributing))
